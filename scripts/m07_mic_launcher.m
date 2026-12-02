// Local macOS launcher: start Python in this process, not via a shell or exec.
// Keep the app bundle as the requesting process so the operator can verify
// microphone permission attribution before granting access.
#import <AVFoundation/AVFoundation.h>
#import <Foundation/Foundation.h>
#include <dlfcn.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

#ifndef JEFF_MIC_REQUEST
#define JEFF_MIC_REQUEST JeffMicProbeRequest
#endif

static bool bundle_identity(void) {
    NSBundle *bundle = NSBundle.mainBundle;
    return [bundle.bundleIdentifier isEqualToString:@JEFF_BUNDLE_ID] &&
           [bundle.infoDictionary[@"NSMicrophoneUsageDescription"] length] > 0;
}

__attribute__((visibility("default"))) int JEFF_MIC_REQUEST(void) {
    static bool requested = false;
    if (!NSThread.isMainThread || !bundle_identity() || requested ||
        [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio] !=
            AVAuthorizationStatusNotDetermined) {
        return 0;
    }
    requested = true;
    [AVCaptureDevice requestAccessForMediaType:AVMediaTypeAudio
                            completionHandler:^(__unused BOOL granted) {}];
    return 1;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (!bundle_identity()) {
            fputs("Missing dedicated Jeff macOS bundle identity.\n", stderr);
            return 1;
        }
        void *python = dlopen(JEFF_PY_LIBRARY, RTLD_NOW | RTLD_GLOBAL);
        if (!python) {
            fprintf(stderr, "Could not load local Python: %s\n", dlerror());
            return 1;
        }
        int (*run)(int, char **) = dlsym(python, "Py_BytesMain");
        if (!run) {
            fputs("Could not resolve Python launcher entry point.\n", stderr);
            return 1;
        }
        char *args[] = {JEFF_PY_EXECUTABLE, "-I", "-B", "-c", JEFF_PY_ENTRY, NULL, NULL, NULL, NULL};
#ifdef JEFF_DESKTOP_APP
        if (argc != 3 && (argc != 4 || strcmp(argv[3], "--voice-settings") != 0)) {
            fputs("Use jeff desktop to launch the Jeff app.\n", stderr);
            return 1;
        }
        for (int i = 1; i < argc; i++) args[i + 4] = argv[i];
        return run(argc + 4, args);
#else
        // A fresh Mic Check process can inspect permission without entering Qt.
        if (argc == 2 && strcmp(argv[1], "--permission-status") == 0 &&
            strcmp(JEFF_BUNDLE_ID, "local.jeff.m07-mic-check") == 0) {
            args[5] = argv[1];
            return run(6, args);
        }
        // The desktop proof accepts two installation paths and an optional speech flag.
        if (argc == 3 || argc == 4) {
            for (int i = 1; i < argc; i++) args[i + 4] = argv[i];
            return run(argc + 4, args);
        }
        return run(5, args);
#endif
    }
}
