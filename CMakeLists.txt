cmake_minimum_required(VERSION 3.16)

file(STRINGS xenhood.py _version_line REGEX "^__version__ = ")
string(REGEX REPLACE ".*'(.*)'.*" "\\1" XENHOOD_VERSION "${_version_line}")
project(xenhood VERSION ${XENHOOD_VERSION} LANGUAGES NONE)

option(BUILD_CLI "Install the xenhood command and its desktop files" ON)
set(BUILD_KIO "AUTO" CACHE STRING "Build the KDE KIO worker for xbdm:// (ON, OFF or AUTO)")
set_property(CACHE BUILD_KIO PROPERTY STRINGS AUTO ON OFF)

# The KIO worker is optional: AUTO builds it when KDE Frameworks 6 is available.
set(_kio OFF)
if(BUILD_KIO STREQUAL "AUTO")
    include(CheckLanguage)
    check_language(CXX)
    find_package(ECM 6.0.0 QUIET NO_MODULE)
    if(CMAKE_CXX_COMPILER AND ECM_FOUND)
        enable_language(CXX)
        list(APPEND CMAKE_MODULE_PATH ${ECM_MODULE_PATH})
        include(KDEInstallDirs) # before anything that pulls in GNUInstallDirs
        find_package(Qt6 6.5.0 QUIET COMPONENTS Core Network)
        find_package(KF6KIO 6.0.0 QUIET)
        find_package(KF6I18n 6.0.0 QUIET)
        if(Qt6_FOUND AND KF6KIO_FOUND AND KF6I18n_FOUND)
            set(_kio ON)
        endif()
    endif()
    if(NOT _kio)
        message(STATUS "KDE Frameworks 6 not found: not building the KIO worker (-DBUILD_KIO=ON to require it)")
    endif()
elseif(BUILD_KIO)
    enable_language(CXX)
    set(_kio ON)
endif()
if(_kio)
    add_subdirectory(kio)
endif()

include(GNUInstallDirs)

if(BUILD_CLI)
    # A single Python file with no dependencies beyond the standard library.
    install(PROGRAMS xenhood.py DESTINATION ${CMAKE_INSTALL_BINDIR} RENAME xenhood)
    install(FILES data/xenhood.desktop DESTINATION ${CMAKE_INSTALL_DATADIR}/applications)
    install(FILES data/xenhood-mime.xml DESTINATION ${CMAKE_INSTALL_DATADIR}/mime/packages)
    install(FILES data/xenhood-servicemenu.desktop DESTINATION ${CMAKE_INSTALL_DATADIR}/kio/servicemenus)
    install(FILES README.md data/optional/xenhood-console-servicemenu.desktop
            DESTINATION ${CMAKE_INSTALL_DATADIR}/doc/xenhood)
endif()

# End-to-end tests against the mock console in tests/.
enable_testing()
if(BUILD_CLI)
    add_test(NAME cli COMMAND ${CMAKE_CURRENT_SOURCE_DIR}/tests/run.sh)
endif()
if(_kio)
    add_test(NAME kio COMMAND ${CMAKE_CURRENT_SOURCE_DIR}/tests/kio.sh ${CMAKE_BINARY_DIR})
endif()
