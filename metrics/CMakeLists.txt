find_package(Python3 REQUIRED COMPONENTS Interpreter)
add_test(NAME test_analysis COMMAND ${Python3_EXECUTABLE} ${PROJECT_SOURCE_DIR}/tests/test_analysis.py)
add_test(NAME test_experiments COMMAND ${Python3_EXECUTABLE} ${PROJECT_SOURCE_DIR}/tests/test_experiments.py)
set_tests_properties(test_analysis test_experiments PROPERTIES TIMEOUT 20)