find_package(Python3 REQUIRED COMPONENTS Interpreter)
add_test(NAME test_analysis COMMAND ${Python3_EXECUTABLE} ${PROJECT_SOURCE_DIR}/tests/test_analysis.py)
add_test(NAME test_experiments COMMAND ${Python3_EXECUTABLE} ${PROJECT_SOURCE_DIR}/tests/test_experiments.py)
add_test(NAME test_sweep COMMAND ${Python3_EXECUTABLE} -m unittest discover
  -s ${PROJECT_SOURCE_DIR}/tests -p test_sweep.py)
add_test(NAME test_stale_info COMMAND ${Python3_EXECUTABLE} -m unittest discover
  -s ${PROJECT_SOURCE_DIR}/tests -p test_stale_info.py)
add_test(NAME test_network_monitor COMMAND ${Python3_EXECUTABLE} -m unittest discover
  -s ${PROJECT_SOURCE_DIR}/tests -p test_network_monitor.py)
set_tests_properties(test_analysis test_experiments PROPERTIES TIMEOUT 300)
set_tests_properties(test_sweep test_stale_info test_network_monitor
  PROPERTIES TIMEOUT 300 WORKING_DIRECTORY ${PROJECT_SOURCE_DIR})