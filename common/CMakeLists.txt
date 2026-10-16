file(GLOB COMMON_SOURCES CONFIGURE_DEPENDS ${CMAKE_CURRENT_SOURCE_DIR}/src/*.cpp)

add_library(common STATIC ${COMMON_SOURCES})
add_library(prequal::common ALIAS common)

# PUBLIC so anything linking `common` can #include "transport.h", "clock.h", ...
target_include_directories(common PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/include)

target_compile_options(common PRIVATE -Wall -Wextra)
