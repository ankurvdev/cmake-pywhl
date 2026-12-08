/* The platform tag probe of PyWhlConfig.cmake, which compiles this file with the project's toolchain, as C or C++, and reads the tag of the
   wheels from the object file, where it appears as INFO:pywhl_tag[<tag>]. The compiler's predefined macros and the C library's headers
   describe the target, also when cross compiling, so nothing here needs to run. Universal macOS builds compile the file once per
   architecture, and PyWhlConfig.cmake combines the two tags into universal2.

   To see the tag of a toolchain: cc -c platform_tag.c -o probe.o && strings probe.o | grep pywhl_tag */

#include <stdlib.h> /* glibc's version macros, and musl's marks */

#define PYWHL_STR2(x) #x
#define PYWHL_STR(x) PYWHL_STR2(x)

/* The architectures that pip installs manylinux wheels for, armv7l only with the hard-float ABI, by the names of Linux tags */
#if defined(__x86_64__)
#define PYWHL_ARCH "x86_64"
#elif defined(__aarch64__)
#define PYWHL_ARCH "aarch64"
#elif defined(__i386__)
#define PYWHL_ARCH "i686"
#elif defined(__arm__) && defined(__ARM_ARCH) && __ARM_ARCH == 7 && defined(__ARM_PCS_VFP)
#define PYWHL_ARCH "armv7l"
#elif defined(__powerpc64__) && defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
#define PYWHL_ARCH "ppc64le"
#elif defined(__powerpc64__)
#define PYWHL_ARCH "ppc64"
#elif defined(__s390x__)
#define PYWHL_ARCH "s390x"
#elif defined(__riscv) && defined(__riscv_xlen) && __riscv_xlen == 64
#define PYWHL_ARCH "riscv64"
#elif defined(__loongarch__) && defined(__loongarch_grlen) && __loongarch_grlen == 64
#define PYWHL_ARCH "loongarch64"
#endif

#if defined(_WIN32)
/* ARM64EC defines _M_X64 too, but its binaries run only on ARM64 Windows. */
#if defined(_M_ARM64EC) || defined(__arm64ec__)
#define PYWHL_TAG "win_arm64ec"
#elif defined(_M_X64) || defined(__x86_64__)
#define PYWHL_TAG "win_amd64"
#elif defined(_M_ARM64) || defined(__aarch64__)
#define PYWHL_TAG "win_arm64"
#elif defined(_M_IX86) || defined(__i386__)
#define PYWHL_TAG "win32"
#endif

#elif defined(__linux__) && defined(PYWHL_ARCH) && defined(__GLIBC__)
/* PEP 600: the glibc version of the headers bounds the versions of the glibc symbols that the binaries need. */
#define PYWHL_TAG "manylinux_" PYWHL_STR(__GLIBC__) "_" PYWHL_STR(__GLIBC_MINOR__) "_" PYWHL_ARCH

#elif defined(__linux__) && defined(PYWHL_ARCH) && defined(__DEFINED_size_t)
/* PEP 656: musl names no version, by design, but its headers mark the types that they define, as stdlib.h does size_t, and musl 1.2
   added __REDIR to features.h for its 64-bit time_t. Releases after 1.2 need a check here. */
#if defined(__REDIR)
#define PYWHL_TAG "musllinux_1_2_" PYWHL_ARCH
#else
#define PYWHL_TAG "musllinux_1_1_" PYWHL_ARCH
#endif

#elif defined(__ENVIRONMENT_MAC_OS_X_VERSION_MIN_REQUIRED__) && (defined(__aarch64__) || defined(__x86_64__))
/* macOS tags name the oldest release that the binaries load on, which is the deployment target, as 1090 for 10.9, 101500 for 10.15 or
   120300 for 12.3, by its major version alone from macOS 11 on, the first release for arm64. The preprocessor cannot compute strings, so
   the tag spells its digits as characters. */
#define PYWHL_MACOS __ENVIRONMENT_MAC_OS_X_VERSION_MIN_REQUIRED__
#define PYWHL_DIGIT(n) ('0' + (n) % 10)
#if defined(__aarch64__) && PYWHL_MACOS < 110000
#define PYWHL_RELEASE '1', '1', '_', '0'
#elif PYWHL_MACOS >= 110000
#define PYWHL_RELEASE PYWHL_DIGIT(PYWHL_MACOS / 100000), PYWHL_DIGIT(PYWHL_MACOS / 10000), '_', '0'
#elif PYWHL_MACOS >= 10000
#define PYWHL_RELEASE '1', '0', '_', PYWHL_DIGIT(PYWHL_MACOS / 1000), PYWHL_DIGIT(PYWHL_MACOS / 100)
#else
#define PYWHL_RELEASE '1', '0', '_', PYWHL_DIGIT(PYWHL_MACOS / 10)
#endif
#if defined(__aarch64__)
#define PYWHL_MACOS_ARCH 'a', 'r', 'm', '6', '4'
#else
#define PYWHL_MACOS_ARCH 'x', '8', '6', '_', '6', '4'
#endif
#endif

/* The tag, in pieces so that only the compiled tag matches, and empty for targets that the probe does not know */
extern char const pywhl_tag[];
/* clang-format off */
#if defined(PYWHL_RELEASE)
char const pywhl_tag[] = {'I', 'N', 'F', 'O', ':', 'p', 'y', 'w', 'h', 'l', '_', 't', 'a', 'g', '[', 'm', 'a', 'c', 'o', 's', 'x', '_',
                          PYWHL_RELEASE, '_', PYWHL_MACOS_ARCH, ']', '\0'};
#elif defined(PYWHL_TAG)
char const pywhl_tag[] = "INFO" ":" "pywhl_tag[" PYWHL_TAG "]";
#else
char const pywhl_tag[] = "";
#endif
/* clang-format on */
