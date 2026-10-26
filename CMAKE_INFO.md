# CMake: A practical guide from zero to your project

The key idea to understand is this: CMake describes how your code should be built. It tells the build system which source files belong together, where headers live, which libraries depend on which others, and how to build tests.

You do not need a global `main()` program. You can have multiple independent executables, each using a shared library.

Let's build your project step by step.

## 1. Understand your project structure

Suppose your folders look like this:

```
my-project/
├── CMakeLists.txt
├── common/
│   ├── CMakeLists.txt
│   ├── include/
│   │   └── common/
│   │       └── utils.hpp
│   └── src/
│       └── utils.cpp
├── program1/
│   ├── CMakeLists.txt
│   ├── include/
│   │   └── program1.hpp
│   └── src/
│       └── main.cpp
├── program2/
│   ├── CMakeLists.txt
│   ├── include/
│   │   └── program2.hpp
│   └── src/
│       └── main.cpp
└── test/
    ├── CMakeLists.txt
    └── test_common.cpp
```

Each `CMakeLists.txt` describes a part of the build.

- Root `CMakeLists.txt`: coordinates the entire project.
- `common/CMakeLists.txt`: defines the shared code as a library.
- `program1/CMakeLists.txt` and `program2/CMakeLists.txt`: define separate executables.
- `test/CMakeLists.txt`: defines test executables or test cases.

Think of these files as a hierarchy of build instructions, not as separate build systems.

## 2. The terminology you need

Target

A named thing CMake knows how to build: an executable, a library, or a custom build step.

```
add_executable(program1 src/main.cpp)
```

Executable

A runnable program, usually produced as a binary such as `program1`.

```
add_executable(program1 src/main.cpp)
```

Library

Reusable code that other targets can use.

```
add_library(common src/utils.cpp)
```

Header search path

A directory the compiler searches when it encounters `#include`.

```
target_include_directories(common PUBLIC include)
```

Linking

Combining object code and libraries into an executable, or connecting a library to another target. In CMake, `target_link_libraries()` also expresses dependencies between targets.

Subdirectory

A directory whose `CMakeLists.txt` is processed as part of the parent project's configuration.

```
add_subdirectory(common)
```

One important distinction: including a header is not the same as linking a library. Headers tell the compiler about declarations; linking supplies compiled implementations when needed.

## 3. Write the root `CMakeLists.txt`

This is the entry point for your project.

```
cmake_minimum_required(VERSION 3.20)

project(MyProject LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_subdirectory(common)
add_subdirectory(program1)
add_subdirectory(program2)
add_subdirectory(test)
```

Let's understand each line.

| Syntax                                 | Meaning                                                      |
| -------------------------------------- | ------------------------------------------------------------ |
| `cmake_minimum_required(VERSION 3.20)` | Specifies the minimum CMake version expected by the project. |
| `project(MyProject LANGUAGES CXX)`     | Names the project and enables C++.                           |
| `set(...)`                             | Defines or modifies a CMake variable.                        |
| `add_subdirectory(common)`             | Processes `common/CMakeLists.txt`.                           |
| `add_subdirectory(program1)`           | Processes `program1/CMakeLists.txt`.                         |

The root file doesn't need to know every source file. It delegates the details to each directory.

For example, when CMake reaches `add_subdirectory(common)`, it processes `common/CMakeLists.txt` and adds the targets defined there to the same overall build.

There is no requirement for a single application or a single `main()` function.

Terminology: `CMAKE_CURRENT_SOURCE_DIR` refers to the directory of the `CMakeLists.txt` currently being processed. `CMAKE_SOURCE_DIR` refers to the root source directory of the whole project.

## 4. Make `common` a library

Create `common/CMakeLists.txt`:

```
add_library(common STATIC
    src/utils.cpp
)

target_include_directories(common
    PUBLIC
        ${CMAKE_CURRENT_SOURCE_DIR}/include
)
```

This is the most important part of your setup.

### What does `add_library()` do?

```
add_library(common STATIC src/utils.cpp)
```

- `common` is the target name.
- `STATIC` means to build a static library.
- `src/utils.cpp` is compiled into that library.

A static library typically produces an archive such as `libcommon.a` on Linux.

You could instead use `SHARED` to build a shared library, or omit the library type to let CMake choose according to `BUILD_SHARED_LIBS`.

### What does `target_include_directories()` do?

```
target_include_directories(common PUBLIC
    ${CMAKE_CURRENT_SOURCE_DIR}/include
)
```

This declares that the `common` target's public headers live in `common/include`.

Suppose `common/include/common/utils.hpp` contains:

```
#pragma once

int add(int a, int b);
```

And `common/src/utils.cpp` contains:

```
#include <common/utils.hpp>

int add(int a, int b) {
    return a + b;
}
```

Notice that the include is:

```
#include <common/utils.hpp>
```

Not `#include "../../common/include/common/utils.hpp"`.

CMake configures the compiler's header search paths so the clean include works.

### What do `PUBLIC`, `PRIVATE`, and `INTERFACE` mean?

These keywords describe how target requirements propagate to other targets.

| Keyword     | Target itself                           | Targets depending on it |
| ----------- | --------------------------------------- | ----------------------- |
| `PRIVATE`   | Uses the setting                        | Do not inherit it       |
| `PUBLIC`    | Uses the setting                        | Inherit it              |
| `INTERFACE` | Does not use it for its own compilation | Inherit it              |

For `common`, `PUBLIC` is correct because its public headers need to be accessible to every target that depends on it.

This mechanism is called usage requirements. It is one of the most useful concepts in modern CMake.

## 5. Configure `program1` and `program2`

Create `program1/CMakeLists.txt`:

```
add_executable(program1
    src/main.cpp
)

target_include_directories(program1
    PRIVATE
        ${CMAKE_CURRENT_SOURCE_DIR}/include
)

target_link_libraries(program1
    PRIVATE
        common
)
```

Create `program2/CMakeLists.txt` similarly:

```
add_executable(program2
    src/main.cpp
)

target_include_directories(program2
    PRIVATE
        ${CMAKE_CURRENT_SOURCE_DIR}/include
)

target_link_libraries(program2
    PRIVATE
        common
)
```

Each program has its own executable target, source files, and include directories.

For example, `program1/src/main.cpp` can contain:

```
#include <common/utils.hpp>
#include <program1.hpp>

int main() {
    return add(2, 3) == 5 ? 0 : 1;
}
```

The `program1.hpp` include assumes that the header is at `program1/include/program1.hpp`.

The critical line is:

```
target_link_libraries(program1 PRIVATE common)
```

It expresses a dependency on the `common` target. Because `common` publishes its include directory, `program1` inherits that directory automatically.

You don't need to repeat the `common/include` path in both programs, and you don't need to manually specify `libcommon.a`.

The same applies to `program2`.

A useful mental model: declare what each target needs, and let CMake work out the build commands and dependency ordering.

## 6. Add tests

You can test `common` without creating any global application.

Create `test/CMakeLists.txt`:

```
add_executable(test_common
    test_common.cpp
)

target_link_libraries(test_common
    PRIVATE
        common
)

enable_testing()

add_test(
    NAME common_tests
    COMMAND test_common
)
```

Create `test/test_common.cpp`:

```
#include <cassert>
#include <common/utils.hpp>

int main() {
    assert(add(2, 3) == 5);
    assert(add(-1, 1) == 0);
}
```

Now you have a separate executable called `test_common`. It links against `common` just like your other programs.

`enable_testing()` enables CTest integration, and `add_test()` registers a test that CTest can execute.

Run the tests with:

```
ctest --test-dir build --output-on-failure
```

Note that `assert()` checks are disabled when `NDEBUG` is defined, which commonly happens in Release builds. For more substantial testing, a framework such as GoogleTest or Catch2 is useful.

## 7. How the pieces fit together

Root `CMakeLists.txt`

Configures the project and adds subdirectories

`common`

Static library

`libcommon.a`

`program1`

Executable

Links `common`

`program2`

Executable

Links `common`

`test_common`

Test executable

Links `common`

The root file brings all these targets into one build. They remain separate executables, and the shared library is compiled only once per applicable build configuration.

## 8. Configure and build the project

Since you're using Ninja, these are the commands you'll typically need.

Run them from the project root, where the top-level `CMakeLists.txt` lives.

Step 1 — Configure

```
cmake -S . -B build -G Ninja
```

`-S .` specifies the source directory. `-B build` specifies the build directory. `-G Ninja` selects Ninja as the build-system generator.

Step 2 — Compile

```
cmake --build build
```

CMake asks Ninja to compile the necessary sources and build all default targets.

Step 3 — Run a particular executable

```
./build/program1/program1
./build/program2/program2
```

The exact output paths depend on your generator and target properties, but these are typical for this structure with Ninja on Linux.

Step 4 — Run tests

```
ctest --test-dir build --output-on-failure
```

Shows the failing test's output when a test fails.

To build just one target:

```
cmake --build build --target program1
cmake --build build --target test_common
```

To reconfigure after changing the project structure or CMake configuration, rerun the configure command. To start from scratch if the build cache becomes inconsistent:

```
rm -rf build
cmake -S . -B build -G Ninja
```

The build directory is generated state; keeping it outside your source directories avoids mixing generated files with your code.

## 9. Learn to read CMake syntax

CMake has a simple command-based syntax. Most commands look like this:

```
command_name(argument1 argument2 ...)
```

For example:

```
add_executable(program1 src/main.cpp)
```

This invokes `add_executable` with two arguments: `program1` and `src/main.cpp`.

### Variables

```
set(MY_SOURCES src/main.cpp src/utils.cpp)

add_executable(program1 ${MY_SOURCES})
```

- `set()` assigns a value to a variable.
- `${MY_SOURCES}` expands the variable's value.
- Lists are commonly represented as semicolon-separated values.

You can also write:

```
set(CMAKE_CXX_STANDARD 20)
```

### Comments

```
# This is a comment.
add_library(common STATIC src/utils.cpp)
```

### Quoting and paths

```
set(PROJECT_NAME "My Project")
```

Quotes are useful when an argument contains spaces. Paths are usually written using forward slashes, including on Windows.

For source files, paths are generally resolved relative to the directory of the `CMakeLists.txt` containing the command. This is why `src/main.cpp` inside `program1/CMakeLists.txt` refers to `program1/src/main.cpp`.

### Conditional configuration

```
if(CMAKE_BUILD_TYPE STREQUAL "Debug")
    message(STATUS "Debug build")
endif()
```

`if()` starts a conditional block, and `endif()` closes it.

### Functions and loops

```
foreach(name program1 program2)
    message(STATUS "Configuring ${name}")
endforeach()
```

`foreach()` iterates through a list. You can also define reusable functions with `function()` and close them with `endfunction()`.

These are the basics of reading CMake files: recognize the command, identify its arguments, expand its variables, and follow its conditional blocks.

## 10. Basic CMake commands worth knowing

| Command                        | Purpose                                         |
| ------------------------------ | ----------------------------------------------- |
| `cmake_minimum_required()`     | Declare the minimum supported CMake version.    |
| `project()`                    | Set project metadata and enabled languages.     |
| `set()`                        | Define a variable.                              |
| `option()`                     | Define a configurable ON/OFF option.            |
| `add_subdirectory()`           | Include another directory's build instructions. |
| `add_executable()`             | Define an executable target.                    |
| `add_library()`                | Define a library target.                        |
| `target_sources()`             | Add source files to an existing target.         |
| `target_include_directories()` | Configure header search paths.                  |
| `target_link_libraries()`      | Declare library and target dependencies.        |
| `target_compile_features()`    | Request compiler language features.             |
| `target_compile_options()`     | Set compiler-specific options for a target.     |
| `find_package()`               | Locate an external package.                     |
| `message()`                    | Print configuration messages.                   |
| `enable_testing()`             | Enable CTest integration.                       |
| `add_test()`                   | Register a test command.                        |
| `install()`                    | Describe installation rules.                    |

Two practical examples:

```
option(ENABLE_EXTRA_CHECKS "Enable extra checks" OFF)

if(ENABLE_EXTRA_CHECKS)
    target_compile_definitions(program1 PRIVATE EXTRA_CHECKS)
endif()
```

Configure with:

```
cmake -S . -B build -G Ninja -DENABLE_EXTRA_CHECKS=ON
```

Another example for requesting a C++ language feature:

```
target_compile_features(common PUBLIC cxx_std_20)
```

This requests C++20 support for `common` and propagates the requirement to consumers. For a library, this is often a better way to declare its language requirement than relying entirely on a project-wide standard variable.

## 11. Three rules for writing maintainable CMake

1. Prefer target-specific commands. Use `target_include_directories()` instead of the older global `include_directories()` for ordinary project code.
2. Express dependencies explicitly. If `program1` uses `common`, write `target_link_libraries(program1 PRIVATE common)`. Avoid manually assembling compiler and linker flags when a target already represents the dependency.
3. Keep generated files out of source directories. Use `cmake -S . -B build`, not an in-source build.

One small adjustment to the earlier test setup: put `enable_testing()` in the root `CMakeLists.txt`, next to the other top-level configuration, so CTest is enabled at the project root. Keep `add_test()` in `test/CMakeLists.txt`.

The central concept to remember is that CMake is a target-based build system. Define libraries, executables, their include directories, and their dependencies; CMake generates the Ninja or Make build instructions for you.