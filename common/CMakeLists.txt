add_library(common STATIC
  src/transport_tcp.cpp
  src/config.cpp
  src/wire.cpp
)

# PUBLIC so anything linking `common` can #include "transport.h", "wire.h", ...
target_include_directories(common PUBLIC include)
