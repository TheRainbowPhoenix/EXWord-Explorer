cmake_minimum_required(VERSION 3.15)
project(EXWordExplorer VERSION 0.1 LANGUAGES C ASM)

# drv0/crd0/sys0 are EX-word filesystem mounts, not fx-CP HH3 volumes.
if(NOT FXSDK_PLATFORM_LONG STREQUAL "exword")
  message(FATAL_ERROR "EXWord Explorer must be built with EXWORD.cmake")
endif()

include(GenerateD01)
include(GenerateEXWORDPackage)
find_package(Gint 2.11 REQUIRED)

# Explorer is a native D01 (USB and native FS), not an EDL payload.
# Share the takeover branch's terminal reboot without linking its loader.
include(FetchContent)
set(EDELWEISS_REF "takeover" CACHE STRING "Edelweiss branch, tag or commit")
FetchContent_Declare(edelweiss
  GIT_REPOSITORY https://github.com/TheRainbowPhoenix/Edelweiss.git
  GIT_TAG "${EDELWEISS_REF}")
FetchContent_GetProperties(edelweiss)
if(NOT edelweiss_POPULATED)
  FetchContent_Populate(edelweiss)
endif()

add_executable(explorer
  src/main.c
  "${edelweiss_SOURCE_DIR}/sdk/reboot.S"
  src/explorer_fs.c
  src/explorer_usb.c
  src/usb_screen.c
  src/preview.c
  src/readers/casio_bitmap.c
  src/readers/cjf.c
)
target_include_directories(explorer PRIVATE "${edelweiss_SOURCE_DIR}/sdk")
target_compile_options(explorer PRIVATE
  -Wall -Wextra -Os -flto=auto -fno-pic -fno-pie
  -fno-stack-protector -ffunction-sections -fdata-sections)
target_link_options(explorer PRIVATE
  -flto=auto -nostdlib -no-pie -Wl,--build-id=none
  -Wl,--no-warn-rwx-segments -Wl,-Map=explorer.map
  -Wl,--print-memory-usage)
target_link_libraries(explorer Gint::Gint)

# Opt in only on other firmware with independently verified data1/data2.
option(EXPLORER_ALLOW_UNVERIFIED_DATA_VOLUMES
  "Allow optional data volumes on unrecognized firmware (may hang)" OFF)
if(EXPLORER_ALLOW_UNVERIFIED_DATA_VOLUMES)
  target_compile_definitions(explorer PRIVATE EXPLORER_ALLOW_UNVERIFIED_DATA_VOLUMES=1)
endif()

generate_d01(TARGET explorer
  OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/explorer.d01"
  MODULE "explor")

if(NOT DEFINED EXWORD_METADATA_SOURCE)
  message(FATAL_ERROR "Set EXWORD_METADATA_SOURCE to the EX-word HTML metadata repository")
endif()
generate_exword_package(
  TARGET explorer
  D01 "${CMAKE_CURRENT_BINARY_DIR}/explorer.d01"
  APPID "EXPLR"
  TITLE "EXWord Explorer"
  HTML_DIR "${EXWORD_METADATA_SOURCE}/html"
  OUTPUT_DIR "${CMAKE_CURRENT_BINARY_DIR}/packages"
  LOCALES ja cn)
