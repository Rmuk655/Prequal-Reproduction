#include "support/dead_endpoint.h"

#include <string>

#include <cerrno>
#include <cstdint>

#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

namespace test_support {

  DeadEndpoint::DeadEndpoint() {
    int fd = ::socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return;
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;   // kernel picks a free port; we keep it reserved by not closing
    socklen_t len = sizeof(addr);
    if (::bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0 ||
        ::getsockname(fd, reinterpret_cast<sockaddr*>(&addr), &len) != 0) {
      ::close(fd);
      return;
    }
    // Deliberately no listen(): connects get RST (ECONNREFUSED).
    fd_ = fd;
    ep_ = {"127.0.0.1", std::to_string(ntohs(addr.sin_port))};
  }

  DeadEndpoint::~DeadEndpoint() {
    if (fd_ >= 0) ::close(fd_);
  }

  namespace {

    // Starts a non-blocking connect to 127.0.0.1:port; returns the fd or -1.
    int start_connect(uint16_t port) {
      int fd = ::socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
      if (fd < 0) return -1;
      sockaddr_in addr{};
      addr.sin_family = AF_INET;
      addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
      addr.sin_port = htons(port);
      if (::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0 &&
          errno != EINPROGRESS) {
        ::close(fd);
        return -1;
      }
      return fd;
    }

    // True if the connect on fd is still pending after wait_ms.
    bool still_pending(int fd, int wait_ms) {
      pollfd p{fd, POLLOUT, 0};
      return ::poll(&p, 1, wait_ms) == 0;
    }

  }

  BlackholeEndpoint::BlackholeEndpoint() {
    int fd = ::socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return;
    listen_fd_ = fd;
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    socklen_t len = sizeof(addr);
    if (::bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0 ||
        ::getsockname(fd, reinterpret_cast<sockaddr*>(&addr), &len) != 0 ||
        ::listen(fd, 0) != 0) {
      return;
    }
    const uint16_t port = ntohs(addr.sin_port);
    ep_ = {"127.0.0.1", std::to_string(port)};
    // Fill the accept queue (never accepted), until a further connect hangs.
    for (int i = 0; i < 8 && !ok_; ++i) {
      int probe = start_connect(port);
      if (probe < 0) return;
      if (still_pending(probe, 100)) {
        ok_ = true;
        ::close(probe);
      } else {
        fillers_.push_back(probe);   // it got in: one more slot used up
      }
    }
  }

  BlackholeEndpoint::~BlackholeEndpoint() {
    for (int fd : fillers_) ::close(fd);
    if (listen_fd_ >= 0) ::close(listen_fd_);
  }

}
