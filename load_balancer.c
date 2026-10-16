#include <arpa/inet.h>
#include <asm-generic/errno-base.h>
#include <netdb.h>
#include <signal.h>
#include <netinet/in.h>
#include <string.h>
#include <stdio.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <stdlib.h>
#include <errno.h>
#include <unistd.h>

#define MAX_DESCRP 1048576
// #define MAXPENDING 5
#define BUFFSIZE 1024

int running = 1;
int fd_map[MAX_DESCRP];

void stop_lb(int sig) {
  running = 0;
  return;
}

int main(int argc, char* argv[]) {
  if (argc % 2 != 0 || argc <= 2) {
    printf("Usage: %s [LB PORT] [HOST1/IP] [PORT] [HOST2/IP] [PORT] ...\n", argv[0]);
    return 1;
  }

  char* lb_client_port = argv[1];

  int num_backends = (argc - 2) / 2;
  char **host_names = malloc(num_backends * sizeof(char*));
  char **ports = malloc(num_backends * sizeof(char*));

  for (int i = 0; i < num_backends; i++) {
    host_names[i] = argv[2 + 2 * i];
    ports[i] = argv[3 + 2 * i];
  }

  struct addrinfo backend_hints;
  memset(&backend_hints, 0, sizeof(backend_hints));
  backend_hints.ai_family = AF_UNSPEC;
  backend_hints.ai_socktype = SOCK_STREAM;
  backend_hints.ai_protocol = IPPROTO_TCP;

  struct addrinfo **valid_backend_res = malloc(num_backends * sizeof(struct addrinfo*));
  int valid_backend_cnt = 0;

  printf("Validating backend servers\n");
  for (int i = 0; i < num_backends; i++) {
    struct addrinfo *backend_results;
    int gai_ret = getaddrinfo(host_names[i], ports[i], &backend_hints, &backend_results);
    if (gai_ret != 0) {
      printf("Unable to resolve backend %s:%s\n", host_names[i], ports[i]);
      continue;
    }

    int connected = 0;
    for (struct addrinfo *bres = backend_results; bres != NULL; bres = bres->ai_next) {
      int test_sd = socket(bres->ai_family, bres->ai_socktype, bres->ai_protocol);
      if (test_sd < 0) continue;

      if (connect(test_sd, bres->ai_addr, bres->ai_addrlen) == 0) {
        close(test_sd);
        valid_backend_res[valid_backend_cnt++] = bres;
        connected = 1;
        printf("Backend %s:%s is valid\n", host_names[i], ports[i]);
        break;
      }

      close(test_sd);
    }

    if (!connected) {
      printf("Unable to connect to backend %s:%s\n", host_names[i], ports[i]);
    }
  }
  printf("\n");

  if (valid_backend_cnt == 0) {
    printf("No backends connected. Stopping LB\n");
    free(host_names);
    free(ports);
    free(valid_backend_res);
    return 1;
  }

  struct addrinfo *results, hints;
  memset(&hints, 0, sizeof(hints));
  hints.ai_family = AF_UNSPEC;
  hints.ai_socktype = SOCK_STREAM;
  hints.ai_protocol = IPPROTO_TCP;
  hints.ai_flags = AI_PASSIVE;

  int ret = getaddrinfo(NULL, lb_client_port, &hints, &results);
  if (ret < 0) {
    perror("Unable to find bindable ports\n");
    free(host_names);
    free(ports);
    free(valid_backend_res);
    return 1;
  }

  int max_descriptor = -1;
  fd_set sock_set;
  FD_ZERO(&sock_set);
  int lb_client_socks[2], lb_client_sock_cnt = 0;

  printf("Opening ports for clients\n");
  int cnt = 0;
  for (struct addrinfo *res = results; res != NULL; res = res->ai_next) {
    cnt++;
    printf("===[%d]===\n", cnt);
    printf("IPv4 ? %d, ", res->ai_family == AF_INET);
    printf("IPv6 ? %d\n", res->ai_family == AF_INET6);
    
    int lb_sd = socket(res->ai_family, res->ai_socktype, res->ai_protocol);
    if (lb_sd < 0) {
      printf("Unable to create socket\n");
      continue;
    }

    int one = 1;
    setsockopt(lb_sd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));

    if (res->ai_family == AF_INET6) {
      setsockopt(lb_sd, IPPROTO_IPV6, IPV6_V6ONLY, &one, sizeof(one));
    }
    
    if (bind(lb_sd, res->ai_addr, res->ai_addrlen) < 0) {
      printf("Unable to bind on addr %p\n", (void*)res);
      close(lb_sd);
      continue;
    }

    if (listen(lb_sd, SOMAXCONN) < 0) {
      printf("Unable to listen on sd: %d\n", lb_sd);
      close(lb_sd);
      continue;
    }

    lb_client_socks[lb_client_sock_cnt++] = lb_sd;
    FD_SET(lb_sd, &sock_set);
    printf("Listening on socket, sd: %d\n", lb_sd);
    max_descriptor = max_descriptor < lb_sd ? lb_sd : max_descriptor;
  }
  printf("\n");

  if (max_descriptor == -1) {
    perror("Unable to listen on any socket. Closing LB\n");
    freeaddrinfo(results);
    free(host_names);
    free(ports);
    free(valid_backend_res);
    return 1;
  }

  struct sigaction sa;
  memset(&sa, 0, sizeof(sa));
  sa.sa_handler = stop_lb;
  sigaction(SIGINT, &sa, NULL);
  signal(SIGPIPE, SIG_IGN);

  char buf[BUFFSIZE + 1];
  int last_server_issued_id = 0;

  printf("Starting LB...\n");
  while (running) {
    fd_set curr_sock_set;
    memcpy(&curr_sock_set, &sock_set, sizeof(sock_set));
    
    if (select(max_descriptor + 1, &curr_sock_set, NULL, NULL, NULL) < 0) {
      if (errno == EINTR) break;
      continue;
    }

    for (int sd = 0; sd < max_descriptor + 1; sd++) {
      if (FD_ISSET(sd, &curr_sock_set)) {
        int is_listening_sd = 0;
        for (int i = 0; i < lb_client_sock_cnt; i++) 
          is_listening_sd = is_listening_sd | (lb_client_socks[i] == sd);

        if (is_listening_sd) {
          printf("New client\n");
          struct sockaddr client_sock_addr;
          socklen_t client_sock_addr_len = sizeof(client_sock_addr);
          int client_sd = accept(sd, &client_sock_addr, &client_sock_addr_len);

          if (client_sd < 0) {
            printf("accept() failed\n");
            continue;
          }

          if (client_sd >= FD_SETSIZE) {
            printf("Max FD limit reached. Closing connection.\n");
            close(client_sd);
            continue;
          }

          printf("Client accepted\n");

          int server_id = last_server_issued_id;
          int server_sd = -1;
          printf("Selecting server\n");
          do {
            server_id = (server_id + 1) % valid_backend_cnt;
            struct addrinfo *server_addrinfo = valid_backend_res[server_id];
  
            server_sd = socket(server_addrinfo->ai_family, server_addrinfo->ai_socktype, server_addrinfo->ai_protocol);
            if (server_sd < 0) continue;

            if (server_sd >= FD_SETSIZE) {
              close(server_sd);
              server_sd = -1;
              continue;
            }

            int ret = connect(server_sd, server_addrinfo->ai_addr, server_addrinfo->ai_addrlen);
            if (ret < 0) {
              printf("Server [%d] Connection failed\n", server_id);
              close(server_sd);
              server_sd = -1;
              continue;
            }

            last_server_issued_id = server_id;
            break;
          } while (server_id != last_server_issued_id);

          if (server_sd < 0) {
            printf("All servers are down. Closing connection\n");
            close(client_sd);
            continue;
          }

          fd_map[client_sd] = server_sd;
          fd_map[server_sd] = client_sd;
          FD_SET(server_sd, &sock_set);
          FD_SET(client_sd, &sock_set);
          printf("Connected\n");
          max_descriptor = max_descriptor < client_sd ? client_sd : max_descriptor;
          max_descriptor = max_descriptor < server_sd ? server_sd : max_descriptor;
        } else {
          int dest_sd = fd_map[sd];
          int recv_len = recv(sd, buf, BUFFSIZE, 0);
          int conn_fail = 0;

          if (recv_len < 0) {
            printf("recv() failed\n");
            conn_fail = 1;
          } else if (recv_len == 0) {
            printf("Connection closed from sender\n");
            conn_fail = 1;
          }
          
          if (!conn_fail) {
            int total_sent = 0;
            while (total_sent < recv_len) {
              int send_len = send(dest_sd, buf + total_sent, recv_len - total_sent, 0);
              if (send_len <= 0) {
                printf("send() failed\n");
                conn_fail = 1;
                break;
              }
              total_sent += send_len;
            }
          }

          if (conn_fail) {
            // printf("Connection failed between server and client\n");
            close(sd);
            close(dest_sd);
            fd_map[sd] = -1;
            fd_map[dest_sd] = -1;
            FD_CLR(sd, &sock_set);
            FD_CLR(dest_sd, &sock_set);
          } else {
            printf("Transmitted (%d) -> (%d)\n", sd, dest_sd);
          }
        }
      }
    } 
  }
  
  for (int i = 0; i <= max_descriptor; i++) {
    if (FD_ISSET(i, &sock_set)) {
      close(i);
    }
  }

  freeaddrinfo(results);
  free(host_names);
  free(ports);
  free(valid_backend_res);
  
  printf("LB Stopped cleanly\n");
  return 0;
}