#include "transport.h"

#include <cerrno>
#include <cstring>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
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

  namespace {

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
