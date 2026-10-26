#pragma once
#include <cstddef>
#include <memory>
#include <string>
#include <sys/types.h>

/*
 * Pluggable transport layer. Code that needs to talk over the network depends
 * only on the interfaces below; a concrete transport (TCP today) is chosen
 * once, at startup, by a factory function.
 *
 * Errors: functions that return a pointer give nullptr on failure, functions
 * that return ssize_t give -1; errno is set in both cases.
 *
 * Usage Example
 *
 * #include "transport.h"
 *
 * auto t = transport::make_tcp();
 *
 * // server
 * auto listener = t->listen({"", "9000"});
 * auto conn = listener->accept();
 * char buf[5];
 * conn->recv_all(buf, sizeof(buf));
 *
 * // client
 * auto conn = t->connect({"localhost", "9000"});
 * conn->send_all("hello", 5);
 *
 * // client, giving up after 500 ms
 * auto conn2 = t->connect_timeout({"10.0.0.7", "9000"}, 500);
 */

namespace transport {

  struct Endpoint {
    std::string host;   // hostname or IP; empty means "any local address" when listening
    std::string port;   // numeric port or service name
  };

  class Connection {
   public:
    virtual ~Connection() = default;

    // Single send/recv; may transfer fewer bytes than asked. recv returns 0 on peer close.
    virtual ssize_t send(const void* buf, size_t len) = 0;
    virtual ssize_t recv(void* buf, size_t len) = 0;

    virtual void close() = 0;

    // Underlying descriptor, for use with select/poll/epoll. -1 if closed.
    virtual int fd() const = 0;

    // Loop until all `len` bytes are transferred. Return false on error, or (recv_all)
    // if the peer closes before `len` bytes arrive.
    bool send_all(const void* buf, size_t len);
    bool recv_all(void* buf, size_t len);
  };

  class Listener {
   public:
    virtual ~Listener() = default;

    // Blocks until a client connects. nullptr on error.
    virtual std::unique_ptr<Connection> accept() = 0;

    virtual void close() = 0;
    virtual int fd() const = 0;
  };

  class Transport {
   public:
    virtual ~Transport() = default;

    virtual std::unique_ptr<Connection> connect(const Endpoint& ep) = 0;

    // connect() with a bound: gives up after `timeout_ms` (errno ETIMEDOUT), or
    // as soon as `cancel_fd` (if >= 0, e.g. a shutdown eventfd) becomes
    // readable (errno ECANCELED). timeout_ms <= 0 means no limit. A plain
    // connect() to a host that silently drops SYNs blocks for the kernel's SYN
    // retry period (~2 min), which would wedge prober / connector threads and
    // their shutdown. The returned connection is blocking, like connect()'s.
    // The default implementation ignores both limits and calls connect().
    virtual std::unique_ptr<Connection> connect_timeout(const Endpoint& ep, int timeout_ms,
                                                        int cancel_fd = -1);
    virtual std::unique_ptr<Listener> listen(const Endpoint& ep, int backlog = 128) = 0;
  };

  std::unique_ptr<Transport> make_tcp();

}
