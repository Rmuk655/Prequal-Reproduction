#include <transport.h>

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cstring>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

namespace transport {

  bool Connection::send_all(const void* buf, size_t len) {
    const char* p = static_cast<const char*>(buf);
    while (len > 0) {
      ssize_t n = send(p, len);
      if (n < 0) return false;
      p += n;
      len -= n;
    }
    return true;
  }

  bool Connection::recv_all(void* buf, size_t len) {
    char* p = static_cast<char*>(buf);
    while (len > 0) {
      ssize_t n = recv(p, len);
      if (n <= 0) return false;   // error, or EOF before `len` bytes
      p += n;
      len -= n;
    }
    return true;
  }

  std::unique_ptr<Connection> Transport::connect_timeout(const Endpoint& ep, int timeout_ms,
                                                         int cancel_fd) {
    (void)timeout_ms;
    (void)cancel_fd;
    return connect(ep);
  }

  namespace {

    using SteadyClock = std::chrono::steady_clock;

    bool set_nonblocking(int fd, bool on) {
      int flags = ::fcntl(fd, F_GETFL, 0);
      if (flags < 0) return false;
      flags = on ? (flags | O_NONBLOCK) : (flags & ~O_NONBLOCK);
      return ::fcntl(fd, F_SETFL, flags) == 0;
    }

    // Non-blocking connect of `fd` to `addr`, waiting at most until `deadline`
    // (time_point::max() = forever) or until cancel_fd is readable. Returns 0 on
    // success, otherwise the errno to report. Leaves fd in blocking mode.
    int connect_bounded(int fd, const sockaddr* addr, socklen_t len,
                        SteadyClock::time_point deadline, int cancel_fd) {
      if (!set_nonblocking(fd, true)) return errno;
      int rc;
      do {
        rc = ::connect(fd, addr, len);
      } while (rc < 0 && errno == EINTR);
      if (rc < 0 && errno != EINPROGRESS) return errno;

      while (rc < 0) {
        int wait_ms = -1;
        if (deadline != SteadyClock::time_point::max()) {
          auto left = std::chrono::duration_cast<std::chrono::milliseconds>(
              deadline - SteadyClock::now()).count();
          if (left <= 0) return ETIMEDOUT;
          wait_ms = static_cast<int>(std::min<long long>(left, 60'000));
        }
        pollfd fds[2] = {{fd, POLLOUT, 0}, {cancel_fd, POLLIN, 0}};
        int pr = ::poll(fds, cancel_fd >= 0 ? 2 : 1, wait_ms);
        if (pr < 0) {
          if (errno == EINTR) continue;
          return errno;
        }
        if (cancel_fd >= 0 && (fds[1].revents & POLLIN)) return ECANCELED;
        if (pr == 0) continue;   // re-check the deadline
        int err = 0;
        socklen_t elen = sizeof(err);
        if (::getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &elen) < 0) return errno;
        if (err != 0) return err;
        rc = 0;
      }
      if (!set_nonblocking(fd, false)) return errno;
      return 0;
    }

    class TcpConnection : public Connection {
     public:
      explicit TcpConnection(int fd) : fd_(fd) {}
      ~TcpConnection() override { close(); }

      ssize_t send(const void* buf, size_t len) override {
        ssize_t n;
        do {
          n = ::send(fd_, buf, len, MSG_NOSIGNAL);   // no SIGPIPE; EPIPE is returned instead
        } while (n < 0 && errno == EINTR);
        return n;
      }

      ssize_t recv(void* buf, size_t len) override {
        ssize_t n;
        do {
          n = ::recv(fd_, buf, len, 0);
        } while (n < 0 && errno == EINTR);
        return n;
      }

      void close() override {
        if (fd_ >= 0) {
          ::close(fd_);
          fd_ = -1;
        }
      }

      int fd() const override { return fd_; }

     private:
      int fd_;
    };

    class TcpListener : public Listener {
     public:
      explicit TcpListener(int fd) : fd_(fd) {}
      ~TcpListener() override { close(); }

      std::unique_ptr<Connection> accept() override {
        int cfd;
        do {
          cfd = ::accept(fd_, nullptr, nullptr);
        } while (cfd < 0 && errno == EINTR);
        if (cfd < 0) return nullptr;

        int one = 1;
        setsockopt(cfd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
        return std::make_unique<TcpConnection>(cfd);
      }

      void close() override {
        if (fd_ >= 0) {
          ::close(fd_);
          fd_ = -1;
        }
      }

      int fd() const override { return fd_; }

     private:
      int fd_;
    };

    class TcpTransport : public Transport {
     public:
      std::unique_ptr<Connection> connect(const Endpoint& ep) override {
        addrinfo* res = resolve(ep, false);
        if (!res) return nullptr;

        int fd = -1;
        int err = 0;
        for (addrinfo* ai = res; ai; ai = ai->ai_next) {
          fd = ::socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
          if (fd < 0) { err = errno; continue; }
          if (::connect(fd, ai->ai_addr, ai->ai_addrlen) == 0) break;
          err = errno;
          ::close(fd);
          fd = -1;
        }
        freeaddrinfo(res);

        if (fd < 0) {
          errno = err;
          return nullptr;
        }
        int one = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
        return std::make_unique<TcpConnection>(fd);
      }

      std::unique_ptr<Connection> connect_timeout(const Endpoint& ep, int timeout_ms,
                                                  int cancel_fd) override {
        // Name resolution itself isn't bounded; endpoints are numeric in practice.
        addrinfo* res = resolve(ep, false);
        if (!res) return nullptr;

        const auto deadline = timeout_ms > 0
            ? SteadyClock::now() + std::chrono::milliseconds(timeout_ms)
            : SteadyClock::time_point::max();
        int fd = -1;
        int err = 0;
        for (addrinfo* ai = res; ai; ai = ai->ai_next) {
          fd = ::socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
          if (fd < 0) { err = errno; continue; }
          err = connect_bounded(fd, ai->ai_addr, ai->ai_addrlen, deadline, cancel_fd);
          if (err == 0) break;
          ::close(fd);
          fd = -1;
          if (err == ETIMEDOUT || err == ECANCELED) break;   // the budget covers all addresses
        }
        freeaddrinfo(res);

        if (fd < 0) {
          errno = err;
          return nullptr;
        }
        int one = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
        return std::make_unique<TcpConnection>(fd);
      }

      std::unique_ptr<Listener> listen(const Endpoint& ep, int backlog) override {
        addrinfo* res = resolve(ep, true);
        if (!res) return nullptr;

        int fd = -1;
        int err = 0;
        for (addrinfo* ai = res; ai; ai = ai->ai_next) {
          fd = ::socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
          if (fd < 0) { err = errno; continue; }

          int one = 1;
          setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
          if (::bind(fd, ai->ai_addr, ai->ai_addrlen) == 0 && ::listen(fd, backlog) == 0) break;
          err = errno;
          ::close(fd);
          fd = -1;
        }
        freeaddrinfo(res);

        if (fd < 0) {
          errno = err;
          return nullptr;
        }
        return std::make_unique<TcpListener>(fd);
      }

     private:
      // getaddrinfo failures aren't errno-based, so map them to something usable.
      static addrinfo* resolve(const Endpoint& ep, bool passive) {
        addrinfo hints;
        std::memset(&hints, 0, sizeof(hints));
        hints.ai_family = AF_UNSPEC;
        hints.ai_socktype = SOCK_STREAM;
        hints.ai_protocol = IPPROTO_TCP;
        if (passive) hints.ai_flags = AI_PASSIVE;

        addrinfo* res = nullptr;
        const char* host = ep.host.empty() ? nullptr : ep.host.c_str();
        int rc = getaddrinfo(host, ep.port.c_str(), &hints, &res);
        if (rc != 0) {
          errno = (rc == EAI_SYSTEM) ? errno : EINVAL;
          return nullptr;
        }
        return res;
      }
    };

  }  // namespace

  std::unique_ptr<Transport> make_tcp() {
    return std::make_unique<TcpTransport>();
  }

}  // namespace transport
