cmake_minimum_required(VERSION 3.16)
# Builds on its own or as part of the top-level project.
project(kio-xbdm LANGUAGES CXX)

set(QT_MIN_VERSION "6.5.0")
set(KF_MIN_VERSION "6.0.0")

find_package(ECM ${KF_MIN_VERSION} REQUIRED NO_MODULE)
set(CMAKE_MODULE_PATH ${ECM_MODULE_PATH})

include(KDEInstallDirs)
include(KDECMakeSettings)
include(KDECompilerSettings NO_POLICY_SCOPE)
include(FeatureSummary)

find_package(Qt6 ${QT_MIN_VERSION} REQUIRED COMPONENTS Core Network)
find_package(KF6 ${KF_MIN_VERSION} REQUIRED COMPONENTS KIO I18n)

add_definitions(-DTRANSLATION_DOMAIN=\"kio6_xbdm\")

add_library(kio_xbdm MODULE xbdmworker.cpp)
target_link_libraries(kio_xbdm PRIVATE Qt6::Core Qt6::Network KF6::KIOCore KF6::I18n)
set_target_properties(kio_xbdm PROPERTIES
    OUTPUT_NAME "xbdm"
    LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/bin/kf6/kio"
)

install(TARGETS kio_xbdm DESTINATION ${KDE_INSTALL_PLUGINDIR}/kf6/kio)
# "Xbox 360 Consoles" in the file manager's Network view
install(FILES xbdm-network.desktop DESTINATION ${KDE_INSTALL_DATADIR}/remoteview)
# Context-menu actions for xbdm:// folders
install(FILES xbdm-console-servicemenu.desktop DESTINATION ${KDE_INSTALL_DATADIR}/kio/servicemenus)

if(CMAKE_SOURCE_DIR STREQUAL CMAKE_CURRENT_SOURCE_DIR)
    feature_summary(WHAT ALL INCLUDE_QUIET_PACKAGES FATAL_ON_MISSING_REQUIRED_PACKAGES)
endif()
