cmake_minimum_required(VERSION 3.20)
project(atmolab LANGUAGES CXX)

add_executable(atmolab atmolab.cpp)
target_compile_features(atmolab PRIVATE cxx_std_20)
target_compile_definitions(atmolab PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
target_compile_options(atmolab PRIVATE /W4 /permissive- /utf-8)
target_link_libraries(atmolab PRIVATE d3d12 dxgi)
set_target_properties(atmolab PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# (the radar lab needs the radar replacement's private sources)
if(EXISTS ${CMAKE_CURRENT_SOURCE_DIR}/radarlab.cpp)
add_executable(radarlab radarlab.cpp)
target_compile_features(radarlab PRIVATE cxx_std_20)
target_compile_definitions(radarlab PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE _CRT_SECURE_NO_WARNINGS)
target_compile_options(radarlab PRIVATE /W4 /permissive- /utf-8)
target_link_libraries(radarlab PRIVATE d3d12)
set_target_properties(radarlab PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# radarlab's vertex shader, packed like the stock radar shaders' signatures.
file(GLOB DXC_CANDIDATES "C:/Program Files (x86)/Windows Kits/10/bin/10.*/x64/dxc.exe")
list(SORT DXC_CANDIDATES)
list(GET DXC_CANDIDATES -1 DXC)
set(RADARLAB_VS ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab/radarlab_vs.cso)
add_custom_command(OUTPUT ${RADARLAB_VS}
    COMMAND ${DXC} -nologo -T vs_6_7 -E main -O3 -pack-optimized -Fo ${RADARLAB_VS} ${CMAKE_CURRENT_SOURCE_DIR}/radarlab_vs.hlsl
    DEPENDS ${CMAKE_CURRENT_SOURCE_DIR}/radarlab_vs.hlsl)
add_custom_target(radarlab_vs ALL DEPENDS ${RADARLAB_VS})
add_dependencies(radarlab radarlab_vs)
endif()

# The clouds' Monte Carlo reference (tools/cloud_ref.py; the shader is tools/lab/cloud_ref.hlsl).
add_executable(cloudref cloudref.cpp)
target_compile_features(cloudref PRIVATE cxx_std_20)
target_compile_definitions(cloudref PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
target_compile_options(cloudref PRIVATE /W4 /permissive- /utf-8)
target_link_libraries(cloudref PRIVATE d3d12 dxgi)
set_target_properties(cloudref PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# The aircraft lights' tracer on the GPU (tools/test_own_lights.py; the shader is shaders/src/lamp_shadows.hlsl).
add_executable(lamplab lamplab.cpp)
target_compile_features(lamplab PRIVATE cxx_std_20)
target_compile_definitions(lamplab PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
target_compile_options(lamplab PRIVATE /W4 /permissive- /utf-8)
target_link_libraries(lamplab PRIVATE d3d12 dxgi)
set_target_properties(lamplab PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

add_executable(psotest psotest.cpp)
target_compile_features(psotest PRIVATE cxx_std_20)
target_compile_definitions(psotest PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
target_compile_options(psotest PRIVATE /W4 /permissive- /utf-8)
target_link_libraries(psotest PRIVATE d3d12)
set_target_properties(psotest PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# The METAR anchoring's station set (tools/test_cloud_stations.py).
add_executable(cloud_stations_test cloud_stations_test.cpp)
target_compile_features(cloud_stations_test PRIVATE cxx_std_20)
target_compile_definitions(cloud_stations_test PRIVATE NOMINMAX)
target_compile_options(cloud_stations_test PRIVATE /W4 /permissive- /utf-8)
target_include_directories(cloud_stations_test PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../../addon/src)
set_target_properties(cloud_stations_test PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# The EFB app's settings, add-on side (tools/test_settings_bridge.py).
add_executable(settings_bridge_test settings_bridge_test.cpp ../../addon/src/settings_bridge.cpp)
target_compile_features(settings_bridge_test PRIVATE cxx_std_20)
target_compile_definitions(settings_bridge_test PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
target_compile_options(settings_bridge_test PRIVATE /W4 /permissive- /utf-8)
target_include_directories(settings_bridge_test PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../../addon/src)
set_target_properties(settings_bridge_test PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# The add-on's hotkeys (tools/test_hotkeys.py).
add_executable(hotkeys_test hotkeys_test.cpp ../../addon/src/hotkeys.cpp)
target_compile_features(hotkeys_test PRIVATE cxx_std_20)
target_compile_definitions(hotkeys_test PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
target_compile_options(hotkeys_test PRIVATE /W4 /permissive- /utf-8)
target_include_directories(hotkeys_test PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../../addon/src)
set_target_properties(hotkeys_test PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# The METAR parser and anchoring, layers without a base (tools/test_metar_parse.py).
add_executable(metar_parse_test metar_parse_test.cpp)
target_compile_features(metar_parse_test PRIVATE cxx_std_20)
target_compile_definitions(metar_parse_test PRIVATE NOMINMAX)
target_compile_options(metar_parse_test PRIVATE /W4 /permissive- /utf-8)
target_include_directories(metar_parse_test PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../../addon/src)
set_target_properties(metar_parse_test PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# The performance report's measurement and the sim's settings file (tools/test_perf_report.py).
add_executable(perf_report_test perf_report_test.cpp ../../addon/src/perf_report.cpp)
target_compile_features(perf_report_test PRIVATE cxx_std_20)
target_compile_definitions(perf_report_test PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
target_compile_options(perf_report_test PRIVATE /W4 /permissive- /utf-8)
target_include_directories(perf_report_test PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../../addon/src)
target_link_libraries(perf_report_test PRIVATE d3d12 dxgi version)
set_target_properties(perf_report_test PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# Do the GPU's graphics and compute queues share a timestamp clock? (the performance report's GPU time)
add_executable(queue_clocks_probe queue_clocks_probe.cpp)
target_compile_definitions(queue_clocks_probe PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
target_link_libraries(queue_clocks_probe PRIVATE d3d12)

# The A/B test's request and statistics (tools/test_ab.py).
add_executable(ab_test_test ab_test_test.cpp ../../addon/src/ab_test.cpp)
target_compile_features(ab_test_test PRIVATE cxx_std_20)
target_compile_definitions(ab_test_test PRIVATE NOMINMAX)
target_compile_options(ab_test_test PRIVATE /W4 /permissive- /utf-8)
target_include_directories(ab_test_test PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../../addon/src)
set_target_properties(ab_test_test PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# The cloud constants the add-on computes (tools/test_cloud_constants.py).
add_executable(cloud_constants_test cloud_constants_test.cpp)
target_compile_features(cloud_constants_test PRIVATE cxx_std_20)
target_compile_definitions(cloud_constants_test PRIVATE NOMINMAX)
target_compile_options(cloud_constants_test PRIVATE /W4 /permissive- /utf-8)
target_include_directories(cloud_constants_test PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../../addon/src)
set_target_properties(cloud_constants_test PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# The airport glow map's builder (tools/test_glow_map.py).
add_executable(glow_map_test glow_map_test.cpp)
target_compile_features(glow_map_test PRIVATE cxx_std_20)
target_compile_definitions(glow_map_test PRIVATE NOMINMAX)
target_compile_options(glow_map_test PRIVATE /W4 /permissive- /utf-8)
set_target_properties(glow_map_test PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)

# the airport glow's lattice shader on WARP (tools/test_glow_lattice.py)
add_executable(glowlab glowlab.cpp)
target_compile_features(glowlab PRIVATE cxx_std_20)
target_compile_definitions(glowlab PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE)
target_compile_options(glowlab PRIVATE /W4 /permissive- /utf-8)
target_link_libraries(glowlab PRIVATE d3d12 dxgi)
set_target_properties(glowlab PROPERTIES RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}/../../build/lab)
