include_guard()

define_property(
  GLOBAL
  PROPERTY PYWHL_MODULE_MANIFESTS
  INHERITED
  BRIEF_DOCS "PYWHL Module Manifests"
  FULL_DOCS
    "This property is used to track PYWHL modules available for packaging")

define_property(
  GLOBAL
  PROPERTY PYWHL_TARGET_DEPENDENCIES
  INHERITED
  BRIEF_DOCS "PYWHL Package Target dependencies"
  FULL_DOCS
    "This property is used to track the target dependencies of PYWHL packages")

set(PYWHL_PLATFORM_TAG "" CACHE STRING "Platform tag of the wheels")

function(add_pywhl_module name)
  cmake_parse_arguments("args" "" "EXCLUDE_REGEX" "DATA;SCRIPTS;TARGETS"
                        ${ARGN})

  set(data_files ${args_DATA})
  set(target_libs)
  set(target_bins)

  foreach(tgt ${args_TARGETS})
    get_target_property(type ${tgt} TYPE)
    set(lib_targets STATIC_LIBRARY SHARED_LIBRARY MODULE_LIBRARY)
    if("${type}" IN_LIST lib_targets)
      list(APPEND target_libs $<TARGET_FILE:${tgt}>)
    elseif("${type}" STREQUAL "EXECUTABLE")
      list(APPEND target_bins $<TARGET_FILE:${tgt}>)
    else()
      # For all other target types, we just collect additional files
    endif()
    list(APPEND data_files $<TARGET_PROPERTY:${tgt},PYWHL_ADDITIONAL_FILES>)
  endforeach()

  string(
    JOIN
    "\n"
    contents_package_ini
    "[DEFAULT]"
    "SRC_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
    "NAME=${name}"
    "DATA=${data_files}"
    "SCRIPTS=${args_SCRIPTS}"
    "TARGETS=${args_TARGETS}"
    "TARGET_LIBS=${target_libs}"
    "TARGET_BINS=${target_bins}"
    "EXCLUDE_REGEX=${args_EXCLUDE_REGEX}")

  # Prefix with $<CONFIG> so multi-config generators (e.g. Visual Studio) get a
  # distinct output file per configuration. The content embeds
  # $<TARGET_FILE:...>, which differs per config; without a per-config output
  # name cmake errors with "Evaluation file to be written multiple times with
  # different content".
  set(manifest_file "${CMAKE_CURRENT_BINARY_DIR}/$<CONFIG>_${name}.ini")
  file(
    GENERATE
    OUTPUT "${manifest_file}"
    CONTENT "${contents_package_ini}")

  set_property(GLOBAL APPEND PROPERTY PYWHL_MODULE_MANIFESTS
                                      "${name}:${manifest_file}")
  foreach(tgt ${args_TARGETS})
    set_property(GLOBAL APPEND PROPERTY PYWHL_TARGET_DEPENDENCIES
                                        "${name}:${tgt}")
  endforeach()
endfunction()

# Compiles platform_tag.c with the project's toolchain, as C or C++, and returns the platform tags that it spells out: one, or one per
# architecture of universal macOS builds.
function(_pywhl_probe_tags output_var)
  get_property(languages GLOBAL PROPERTY ENABLED_LANGUAGES)
  if("C" IN_LIST languages)
    set(language "C")
    set(extension "c")
  elseif("CXX" IN_LIST languages)
    set(language "CXX")
    set(extension "cpp")
  else()
    message(FATAL_ERROR "PyWhl derives the platform tag with the C or C++ compiler, but the project enables neither. "
                        "Set PYWHL_PLATFORM_TAG to the platform tag of the wheels.")
  endif()
  # The probe is next to this file, or in it when build.py has bundled the module into one file.
  set(probe "${CMAKE_BINARY_DIR}/CMakeFiles/pywhl/platform_tag.${extension}")
  if(DEFINED PYWHL_CONTENTS_PLATFORM_TAG_C)
    file(WRITE "${probe}" "${PYWHL_CONTENTS_PLATFORM_TAG_C}")
  else()
    configure_file("${PYWHL_CMAKE_DIR}/platform_tag.c" "${probe}" COPYONLY)
  endif()
  # A static library needs no linker, which cross toolchains may not set up. With LTO, clang writes bitcode, which hides the tag.
  set(CMAKE_TRY_COMPILE_TARGET_TYPE STATIC_LIBRARY)
  if(CMAKE_${language}_COMPILER_ID MATCHES "GNU|Clang")
    string(APPEND CMAKE_${language}_FLAGS " -fno-lto")
  endif()
  try_compile(compiled "${CMAKE_BINARY_DIR}/CMakeFiles/pywhl/build" "${probe}" COPY_FILE "${probe}.lib" OUTPUT_VARIABLE output)
  if(NOT compiled)
    message(FATAL_ERROR "PyWhl cannot compile ${probe}, which derives the platform tag. "
                        "Set PYWHL_PLATFORM_TAG to the platform tag of the wheels, or fix the error:\n${output}")
  endif()
  file(STRINGS "${probe}.lib" infos REGEX "INFO:pywhl_tag\\[[^]]+\\]")
  string(REGEX MATCHALL "INFO:pywhl_tag\\[[^]]+\\]" tags "${infos}")
  list(TRANSFORM tags REPLACE "INFO:pywhl_tag\\[([^]]+)\\]" "\\1")
  list(REMOVE_DUPLICATES tags)
  set(${output_var} "${tags}" PARENT_SCOPE)
endfunction()

# Derives the platform tag of the target from the probe: manylinux_2_28_x86_64 or musllinux_1_2_aarch64, which name the C library that the
# binaries need (PEP 600, PEP 656), macosx_10_15_x86_64, macosx_14_0_arm64 or macosx_11_0_universal2, or win_amd64.
function(_pywhl_detected_platform_tag output_var)
  get_property(tag GLOBAL PROPERTY PYWHL_DETECTED_PLATFORM_TAG)
  if(tag)
    set(${output_var} "${tag}" PARENT_SCOPE)
    return()
  endif()

  _pywhl_probe_tags(tags)
  list(LENGTH tags count)
  if(count EQUAL 1)
    set(tag "${tags}")
  elseif(count EQUAL 2 AND tags MATCHES "macosx_[0-9]+_[0-9]+_arm64" AND tags MATCHES "(macosx_[0-9]+_[0-9]+)_x86_64")
    # Universal macOS builds compile the probe once per architecture, so no compile sees both. universal2 tags name the release of the
    # x86_64 binaries, since Macs with arm64 processors start at macOS 11.
    set(tag "${CMAKE_MATCH_1}_universal2")
  else()
    message(FATAL_ERROR "PyWhl knows no platform tag for this target, for which its probe names \"${tags}\". "
                        "Set PYWHL_PLATFORM_TAG to the platform tag of the wheels.")
  endif()
  message(STATUS "PyWhl platform tag: ${tag}")
  set_property(GLOBAL PROPERTY PYWHL_DETECTED_PLATFORM_TAG "${tag}")
  set(${output_var} "${tag}" PARENT_SCOPE)
endfunction()

# The platform tag of the wheels: PYWHL_PLATFORM_TAG, or else the tag that the probe derives
function(_pywhl_platform_tag output_var)
  if(PYWHL_PLATFORM_TAG)
    if(NOT PYWHL_PLATFORM_TAG MATCHES "^[A-Za-z0-9_]+(\\.[A-Za-z0-9_]+)*$")
      message(FATAL_ERROR "PYWHL_PLATFORM_TAG=${PYWHL_PLATFORM_TAG} is not a wheel platform tag")
    endif()
    set(tag "${PYWHL_PLATFORM_TAG}")
  else()
    _pywhl_detected_platform_tag(tag)
  endif()

  # The platform tags that PyPI accepts, retired ones such as manylinux2010_x86_64 aside
  set(linux_arches "x86_64|i686|aarch64|armv7l|ppc64le|s390x|riscv64")
  set(accepted
      "any|win32|win_amd64|win_arm64|linux_armv[67]l"
      "manylinux(2014|_[0-9]+_[0-9]+)_(${linux_arches}|ppc64)"
      "musllinux_[0-9]+_[0-9]+_(${linux_arches})"
      "macosx_(10_[0-9]+|[1-9][0-9]_0)_(x86_64|arm64|universal2)"
      "ios_[0-9]+_[0-9]+_(arm64|x86_64)_iphone(os|simulator)"
      "android_[0-9]+_(armeabi_v7a|arm64_v8a|x86|x86_64)"
      "pyemscripten_[0-9]+_[0-9]+_wasm32")
  list(JOIN accepted "|" accepted)
  # Wheels may name several platform tags, separated by dots, and PyPI checks each one.
  string(REPLACE "." ";" rejected "${tag}")
  list(FILTER rejected EXCLUDE REGEX "^(${accepted})$")
  if(rejected)
    message(WARNING "PyWhl tags the wheels ${tag}, which PyPI rejects. "
                    "To upload them, set PYWHL_PLATFORM_TAG to a platform tag that PyPI accepts.")
  endif()
  set(${output_var} "${tag}" PARENT_SCOPE)
endfunction()

function(_pywhl_generate_whl_name)
  cmake_parse_arguments("args" "" "OUTPUT_VAR;DISTRIBUTION;VERSION;BUILD;" ""
                        ${ARGN})
  # The wheel filename is {distribution}-{version}(-{build tag})?-{python
  # tag}-{abi tag}-{platform tag}.whl. PIP-PYWHLs are both dogmatic about
  # version string formats, but accept sem-ver 2 compliant version-strings. The
  # PYWHL filename, however, needs to encode all `-` as `_` in the
  # version-string.

  string(REPLACE "-" "_" version "${args_VERSION}")
  if(NOT DEFINED args_DISTRIBUTION)
    message(FATAL_ERROR "add_pywhl_package: DISTRIBUTION not specified")
  endif()
  if(NOT DEFINED args_BUILD)
    set(build "")
  else()
    set(build "-${args_BUILD}")
  endif()
  set(build_tag "")
  set(python_tag "cp${Python3_VERSION_MAJOR}${Python3_VERSION_MINOR}")
  string(REPLACE "." "" python_tag "${python_tag}")
  set(abi_tag "abi3")
  _pywhl_platform_tag(platform_tag)
  set(extension whl)

  set(whl_name
      "${args_DISTRIBUTION}-${version}${build}-${python_tag}-${abi_tag}-${platform_tag}.${extension}"
  )
  set(${args_OUTPUT_VAR}
      "${whl_name}"
      PARENT_SCOPE)
endfunction()

function(add_pywhl_package targetName)
  set(build_dir "${CMAKE_CURRENT_BINARY_DIR}")

  cmake_parse_arguments(
    "args"
    ""
    "WHL_FILE_OUTVAR;DEV_TARGET;EDITABLE_TARGET;VERSION;LICENSE_FILE;METADATA_FILE;ENTRY_POINTS_FILE"
    "MODULES"
    ${ARGN})

  if(NOT DEFINED args_DEV_TARGET)
    set(args_DEV_TARGET "${targetName}_dev_whl")
  endif()

  if(NOT DEFINED args_EDITABLE_TARGET)
    set(args_EDITABLE_TARGET "${targetName}_editable_whl")
  endif()

  if(NOT DEFINED args_VERSION)
    set(args_VERSION "0.0.1")
    message(
      WARNING "add_pywhl_package: version not specified. Using VERSION=0.0.1")
  endif()

  if(NOT DEFINED args_LICENSE_FILE AND EXISTS
                                       "${CMAKE_CURRENT_SOURCE_DIR}/LICENSE")
    set(args_LICENSE_FILE "${CMAKE_CURRENT_SOURCE_DIR}/LICENSE")
  endif()

  if(NOT EXISTS "${args_LICENSE_FILE}" AND NOT EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/${args_LICENSE_FILE}")
    message(FATAL_ERROR "License file not found: ${args_LICENSE_FILE}")
  endif()

  if((NOT DEFINED args_METADATA_FILE) AND
    (EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/METADATA") AND
    (NOT IS_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/METADATA"))
    set(args_METADATA_FILE "${CMAKE_CURRENT_SOURCE_DIR}/METADATA")
  endif()

  if(NOT DEFINED args_METADATA_FILE)
    message(
      WARNING
        "Metadata file not found for pywhl package: ${targetName}. Please create one at ${CMAKE_CURRENT_SOURCE_DIR}/METADATA"
    )
  endif()

  if(NOT DEFINED args_ENTRY_POINTS_FILE
     AND EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/entry_points.txt")
    set(args_ENTRY_POINTS_FILE "${CMAKE_CURRENT_SOURCE_DIR}/entry_points.txt")
  endif()

  find_package(Python3 REQUIRED COMPONENTS Interpreter Development.Module)
  find_package(Python3 QUIET COMPONENTS Development.SABIModule)

  get_property(allmanifests GLOBAL PROPERTY PYWHL_MODULE_MANIFESTS)
  get_property(alltargets GLOBAL PROPERTY PYWHL_TARGET_DEPENDENCIES)

  set(manifest_files)
  set(targets)

  foreach(modname ${args_MODULES})
    set(modmanifest "NOTFOUND")
    set(modtargets "")
    foreach(manifest ${allmanifests})
      # Split on the FIRST ":" only. The manifest path contains a Windows
      # drive-letter colon (e.g. C:/...), so splitting on every colon would
      # truncate the path to the drive letter. (pkgname never has a colon.)
      string(FIND "${manifest}" ":" _pywhl_colon)
      string(SUBSTRING "${manifest}" 0 ${_pywhl_colon} pkgname2)
      math(EXPR _pywhl_after "${_pywhl_colon} + 1")
      string(SUBSTRING "${manifest}" ${_pywhl_after} -1 manifestfile)
      if("${modname}" STREQUAL "${pkgname2}")
        set(modmanifest "${manifestfile}")
      endif()
    endforeach()
    foreach(tgt ${alltargets})
      string(REPLACE ":" ";" info ${tgt})
      list(GET info 0 pkgname2)
      list(GET info 1 tgts)
      if("${modname}" STREQUAL "${pkgname2}")
        list(APPEND modtargets ${tgts})
      endif()
    endforeach()
    if("${modmanifest}" STREQUAL "NOTFOUND")
      message(
        FATAL_ERROR
          "add_pywhl_package: pywhl module ${modname} not found for package ${targetName}"
      )
    endif()
    list(APPEND manifest_files "${modmanifest}")
    list(APPEND targets ${modtargets})
  endforeach()
  set(pyexttgt "")
  foreach(tgt ${targets})
    get_target_property(type ${tgt} TYPE)
    set(lib_targets STATIC_LIBRARY SHARED_LIBRARY MODULE_LIBRARY)
    if("${type}" STREQUAL "MODULE_LIBRARY")
      set(pyexttgt ${tgt})
    endif()
  endforeach()

  _pywhl_generate_whl_name(DISTRIBUTION ${targetName} VERSION ${args_VERSION}
                           OUTPUT_VAR whl_name)

  set(editable_whl_file
      "${build_dir}/${targetName}-${args_VERSION}-0.editable-py3-none-any.whl")
  set(whl_file "${build_dir}/${whl_name}")

  message(STATUS "Setting Wheel: ${whl_file}")

  string(
    JOIN
    "\n"
    build_ini
    "[DEFAULT]"
    "NAME=${targetName}"
    "SRC_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
    "VERSION=${args_VERSION}"
    "LICENSE_FILE=${args_LICENSE_FILE}"
    "BUILD_DIR=${build_dir}"
    "MODULE_MANIFESTS=${manifest_files}")
  if(DEFINED args_METADATA_FILE)
    set(build_ini "${build_ini}\nMETADATA_FILE=${args_METADATA_FILE}")
  endif()
  if(DEFINED args_ENTRY_POINTS_FILE)
    set(build_ini "${build_ini}\nENTRY_POINTS_FILE=${args_ENTRY_POINTS_FILE}")
  endif()

  set(manifest_file "${build_dir}/$<CONFIG>_${targetName}_build.ini")
  file(
    GENERATE
    OUTPUT "${manifest_file}"
    CONTENT "${build_ini}")
  set(dev_depfile "${manifest_file}.dev.d")
  set(editable_depfile "${manifest_file}.editable.d")
  set(package_depfile "${manifest_file}.package.d")

  add_custom_command(
    COMMAND
      "${Python3_EXECUTABLE}" "${PYWHL_SCRIPT_FILE_PATH}" --verbose --manifest
      "${manifest_file}" --dep-file "${package_depfile}" --work-dir
      "${build_dir}" --package "${whl_file}"
    OUTPUT "${whl_file}" "${package_depfile}"
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    DEPENDS "${PYWHL_SCRIPT_FILE_PATH}" "${manifest_file}" ${targets}
    DEPFILE "${package_depfile}")

  add_custom_command(
    COMMAND
      "${Python3_EXECUTABLE}" "${PYWHL_SCRIPT_FILE_PATH}" --verbose --manifest
      "${manifest_file}" --dep-file "${dev_depfile}" --work-dir "${build_dir}"
      --install --editable --force-reinstall
    OUTPUT "${dev_depfile}"
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    DEPENDS "${PYWHL_SCRIPT_FILE_PATH}" "${manifest_file}"
    DEPFILE "${dev_depfile}")

  add_custom_command(
    COMMAND
      "${Python3_EXECUTABLE}" "${PYWHL_SCRIPT_FILE_PATH}" --verbose --manifest
      "${manifest_file}" --dep-file "${editable_depfile}" --work-dir
      "${build_dir}" --package "${editable_whl_file}" --editable
    OUTPUT "${editable_whl_file}" "${editable_depfile}"
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    DEPENDS "${PYWHL_SCRIPT_FILE_PATH}" "${manifest_file}"
    DEPFILE "${editable_depfile}")

  add_custom_target(
    ${args_DEV_TARGET} ALL DEPENDS "${dev_depfile}" "${PYWHL_SCRIPT_FILE_PATH}"
                                   "${manifest_file}")

  add_custom_target(
    ${args_EDITABLE_TARGET} ALL
    DEPENDS "${editable_depfile}" "${PYWHL_SCRIPT_FILE_PATH}"
            "${manifest_file}")

  add_custom_target(${targetName} DEPENDS "${whl_file}" "${package_depfile}" ${targets})

  set_target_properties(${args_DEV_TARGET} PROPERTIES WHL_FILE "${whl_file}")
  set_target_properties(${args_DEV_TARGET} PROPERTIES EDITABLE_WHL_FILE
                                                      "${editable_whl_file}")

  get_property(dependencies GLOBAL PROPERTY PYWHL_TARGET_DEPENDENCIES)
  foreach(pkgname ${args_MODULES})
    foreach(dependency ${dependencies})
      string(REPLACE ":" ";" dependencyinfo ${dependency})
      list(GET dependencyinfo 1 deptarget)
      list(GET dependencyinfo 0 pkgname2)
      if("${pkgname}" STREQUAL "${pkgname2}")
        add_dependencies(${targetName} ${deptarget})
        add_dependencies(${args_DEV_TARGET} ${deptarget})
      endif()
    endforeach()
  endforeach()

  if(NOT TARGET all_whl)
    add_custom_target(all_whl)
  endif()
  if(NOT TARGET all_dev_whl)
    add_custom_target(all_dev_whl)
  endif()
  if(NOT TARGET all_editable_whl)
    add_custom_target(all_editable_whl)
  endif()

  add_dependencies(all_dev_whl ${args_DEV_TARGET})
  add_dependencies(all_whl ${targetName} ${args_DEV_TARGET})
  add_dependencies(all_editable_whl ${args_EDITABLE_TARGET} ${args_DEV_TARGET})

  if(DEFINED args_WHL_FILE_OUTVAR)
    set(${args_WHL_FILE_OUTVAR}
        "${whl_file}"
        PARENT_SCOPE)
  endif()
endfunction()

set(PYWHL_CMAKE_DIR "${CMAKE_CURRENT_LIST_DIR}")

macro(PyWhl_Init)
  if(NOT DEFINED PYWHL_SCRIPT_FILE_PATH AND (EXISTS ${PYWHL_CMAKE_DIR}/pywhl.py
                                            ))
    if(NOT EXISTS "${PYWHL_CMAKE_DIR}/editable_finder.py")
      message(FATAL_ERROR "Cannot find ${PYWHL_CMAKE_DIR}/editable_finder.py")
    endif()
    set(PYWHL_SCRIPT_FILE_PATH ${PYWHL_CMAKE_DIR}/pywhl.py)
  endif()
  if(NOT DEFINED PYWHL_SCRIPT_FILE_PATH AND (DEFINED PYWHL_CONTENTS_PYWHL_PY))
    set(PYWHL_SCRIPT_FILE_PATH ${CMAKE_CURRENT_BINARY_DIR}/pywhl.py)
    if(NOT DEFINED PYWHL_CONTENTS_EDITABLE_FINDER_PY)
      message(
        FATAL_ERROR
          "Unable to generate ${CMAKE_CURRENT_BINARY_DIR}/editable_finder.py")
    endif()
    file(
      GENERATE
      OUTPUT "${PYWHL_SCRIPT_FILE_PATH}"
      CONTENT "${PYWHL_CONTENTS_PYWHL_PY}")
    file(
      GENERATE
      OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/editable_finder.py"
      CONTENT "${PYWHL_CONTENTS_EDITABLE_FINDER_PY}")
  endif()
endmacro()

pywhl_init()
