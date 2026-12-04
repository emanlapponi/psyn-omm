// psyn-omm harness shims for compiling the C++ .psyn engines on a desktop
// compiler. The vendored tracker-ce headers are ARM-tuned; this file makes them
// compile natively WITHOUT modifying the tracker-ce checkout.
//
//   - tiny/optional.h only recognizes x86/x64 sentinels; force the x64 sentinel
//     (correct for our 64-bit desktop target).
//   - tiny/optional.h calls libstdc++'s _GLIBCXX_THROW_OR_ABORT; we abort instead.
//   - enum_util.h is replaced wholesale by native_inc/enum_util.h (see there).
#ifndef PSYN_OMM_NATIVE_COMPAT_H
#define PSYN_OMM_NATIVE_COMPAT_H

#define TINY_OPTIONAL_x64

#define _GLIBCXX_THROW_OR_ABORT(x) abort()

#endif
