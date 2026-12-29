#import <AppKit/AppKit.h>
#include <Python.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef FETTLE_PYTHON_VERSION
#define FETTLE_PYTHON_VERSION "3.12"
#endif

static BOOL isNonInteractive(int argc, char **argv) {
    const char *qpa = getenv("QT_QPA_PLATFORM");
    if (qpa && strcmp(qpa, "offscreen") == 0) {
        return YES;
    }
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--smoke-exit") == 0) {
            return YES;
        }
    }
    return NO;
}

static void showFailure(NSString *detail) {
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleCritical;
    alert.messageText = @"Fettle could not start";
    alert.informativeText = detail;
    [alert addButtonWithTitle:@"OK"];
    [alert runModal];
}

int main(int argc, char **argv) {
    @autoreleasepool {
        BOOL nonInteractive = isNonInteractive(argc, argv);
        NSBundle *bundle = NSBundle.mainBundle;
        NSString *resources = bundle.resourcePath;
        NSString *pythonHome = [resources stringByAppendingPathComponent:@"python"];
        NSString *pythonRel = [NSString stringWithFormat:@"bin/python%s", FETTLE_PYTHON_VERSION];
        NSString *pythonExe = [pythonHome stringByAppendingPathComponent:pythonRel];
        NSString *bootstrap = [resources stringByAppendingPathComponent:@"fettle_gui.py"];
        NSString *logPath = [NSHomeDirectory() stringByAppendingPathComponent:
                              @"Library/Logs/Fettle/launcher.log"];

        if (!nonInteractive) {
            [[NSFileManager defaultManager] createDirectoryAtPath:logPath.stringByDeletingLastPathComponent
                                      withIntermediateDirectories:YES attributes:nil error:nil];
            freopen(logPath.fileSystemRepresentation, "a", stderr);
            freopen(logPath.fileSystemRepresentation, "a", stdout);
        }

        NSFileManager *fm = [NSFileManager defaultManager];
        if (!resources || ![fm fileExistsAtPath:bootstrap]) {
            if (!nonInteractive) {
                showFailure(@"The Fettle.app bundle is missing fettle_gui.py. Rebuild with scripts/build_app.sh.");
            }
            return 1;
        }
        if (![fm fileExistsAtPath:pythonHome] || ![fm fileExistsAtPath:pythonExe]) {
            if (!nonInteractive) {
                showFailure(@"The bundled Python runtime inside Fettle.app is incomplete. Rebuild with scripts/build_app.sh.");
            }
            return 1;
        }

        setenv("PYTHONDONTWRITEBYTECODE", "1", 1);
        setenv("PYTHONNOUSERSITE", "1", 1);
        setenv("PYTHONSAFEPATH", "1", 1);
        setenv("FETTLE_APP_BUNDLE", bundle.bundlePath.fileSystemRepresentation, 1);

        // Embed the self-contained bundled Python runtime directly inside
        // Fettle.app's main process so macOS shows only Fettle
        // (com.aaronmontgomery.fettle) in the Dock and Cmd-Tab, with zero
        // external virtualenv or worktree dependencies.
        PyConfig config;
        PyConfig_InitIsolatedConfig(&config);
        config.parse_argv = 0;
        config.write_bytecode = 0;
        config.safe_path = 1;

        PyStatus status = PyConfig_SetBytesString(&config, &config.home, pythonHome.fileSystemRepresentation);
        if (!PyStatus_Exception(status)) {
            status = PyConfig_SetBytesString(&config, &config.executable, pythonExe.fileSystemRepresentation);
        }
        if (!PyStatus_Exception(status)) {
            status = PyConfig_SetBytesString(&config, &config.run_filename, bootstrap.fileSystemRepresentation);
        }
        if (!PyStatus_Exception(status)) {
            status = PyConfig_SetBytesArgv(&config, argc, argv);
        }
        if (!PyStatus_Exception(status)) {
            status = Py_InitializeFromConfig(&config);
        }
        if (PyStatus_Exception(status)) {
            fprintf(stderr, "Fettle Python initialization failed: %s\n", status.err_msg ?: "unknown error");
            PyConfig_Clear(&config);
            if (!nonInteractive) {
                showFailure([@"The Fettle Python runtime failed to initialize. Details: "
                             stringByAppendingString:logPath]);
            }
            return 1;
        }
        PyConfig_Clear(&config);

        int result = Py_RunMain();
        if (result != 0 && !nonInteractive) {
            showFailure([@"Fettle stopped unexpectedly. Details: " stringByAppendingString:logPath]);
        }
        return result;
    }
}
