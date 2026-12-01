cmake_minimum_required(VERSION 3.20)
# The version ReShade shows, and the release's (tools/make_release.py).
project(AtmosphereMod VERSION 0.8.0 LANGUAGES C CXX RC)

set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
set(BUILD_CODEC OFF CACHE BOOL "" FORCE)
set(BUILD_PKGCONFIG_FILES OFF CACHE BOOL "" FORCE)
set(BUILD_TESTING OFF CACHE BOOL "" FORCE)
add_subdirectory(${CMAKE_CURRENT_SOURCE_DIR}/../third_party/openjpeg-2.5.3 openjpeg EXCLUDE_FROM_ALL)

configure_file(src/version.rc.in ${CMAKE_CURRENT_BINARY_DIR}/version.rc @ONLY)
add_library(AtmosphereMod SHARED src/atmosphere_mod.cpp src/weather_feed.cpp src/noaa_gfs.cpp
            src/settings_bridge.cpp src/hotkeys.cpp src/file_dialog.cpp src/perf_report.cpp src/ab_test.cpp
            ${CMAKE_CURRENT_BINARY_DIR}/version.rc)

# The weather feed is an in-process SimConnect client; the SDK's static library
# keeps SimConnect.dll out of the sim's folder.
set(SIMCONNECT_DIR "$ENV{MSFS2024_SDK}/SimConnect SDK")
if(NOT EXISTS "${SIMCONNECT_DIR}/include/SimConnect.h")
    message(FATAL_ERROR "SimConnect SDK not found at ${SIMCONNECT_DIR}; install the MSFS 2024 SDK")
endif()
target_include_directories(AtmosphereMod PRIVATE "${SIMCONNECT_DIR}/include")
target_link_libraries(AtmosphereMod PRIVATE "${SIMCONNECT_DIR}/lib/static/SimConnect.lib" ws2_32 winhttp shlwapi
                      ole32 shell32 uuid  # (ole32, shell32, uuid: the preset import's file dialog)
                      dxgi version        # (the performance report: the GPU, ReShade's version)
                      openjp2)
target_include_directories(AtmosphereMod PRIVATE
                           ${CMAKE_CURRENT_SOURCE_DIR}/../third_party/reshade/include
                           ${CMAKE_CURRENT_SOURCE_DIR}/../third_party/openjpeg-2.5.3/src/lib/openjp2
                           ${CMAKE_CURRENT_BINARY_DIR}/openjpeg/src/lib/openjp2)
target_compile_features(AtmosphereMod PRIVATE cxx_std_20)
target_compile_definitions(AtmosphereMod PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN UNICODE _UNICODE OPJ_STATIC
                           ATMOSPHEREMOD_VERSION="${PROJECT_VERSION}")
target_compile_options(AtmosphereMod PRIVATE $<$<COMPILE_LANGUAGE:CXX>:/W4 /permissive- /utf-8>)

# ReShade loads add-ons by the .addon64 extension. DLL CRT: the static SimConnect
# library is built against it, and the sim already loads it (its package
# depends on the VC++ runtime), so it adds no dependency.
set_target_properties(AtmosphereMod PROPERTIES
    PREFIX ""
    SUFFIX ".addon64"
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}"
    MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>DLL")
