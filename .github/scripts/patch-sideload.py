import os
import subprocess
import sys

def replace_once(path, old, new, label):
    with open(path, "r", encoding="utf-8") as f:
        s = f.read()
    assert old in s, f"Pattern not found ({label}) in {path}"
    s = s.replace(old, new, 1)
    with open(path, "w", encoding="utf-8") as f:
        f.write(s)
    print(f"Patched {path} ({label}).")

# 1) Allow expired fake provisioning profiles in rules_apple plisttool
replace_once(
    "build-system/bazel-rules/rules_apple/tools/plisttool/plisttool.py",
    "if expire and expire < datetime.datetime.now():",
    "if False and expire and expire < datetime.datetime.now():",
    "allow expired fake profiles",
)

# 2) Sideload App Group fallback in main.m + set GG_SIDELOAD_FALLBACK=1 when triggered
main_m = """#import <UIKit/UIKit.h>
#import <objc/runtime.h>
#import <stdlib.h>

@interface NSFileManager (GGSideloadAppGroup)
- (NSURL *)gg_containerURLForSecurityApplicationGroupIdentifier:(NSString *)groupIdentifier;
@end

@implementation NSFileManager (GGSideloadAppGroup)

- (NSURL *)gg_containerURLForSecurityApplicationGroupIdentifier:(NSString *)groupIdentifier {
    NSURL *url = [self gg_containerURLForSecurityApplicationGroupIdentifier:groupIdentifier];
    if (url != nil) {
        return url;
    }
    setenv("GG_SIDELOAD_FALLBACK", "1", 1);
    NSURL *base = [self URLsForDirectory:NSApplicationSupportDirectory inDomains:NSUserDomainMask].firstObject;
    if (base == nil) {
        base = [self URLsForDirectory:NSDocumentDirectory inDomains:NSUserDomainMask].firstObject;
    }
    if (base == nil) {
        return nil;
    }
    NSString *folder = groupIdentifier.length > 0 ? groupIdentifier : @"default";
    NSURL *fallback = [[base URLByAppendingPathComponent:@"AppGroup" isDirectory:YES]
                        URLByAppendingPathComponent:folder
                                        isDirectory:YES];
    [self createDirectoryAtURL:fallback withIntermediateDirectories:YES attributes:nil error:nil];
    return fallback;
}

@end

int main(int argc, char *argv[]) {
    @autoreleasepool {
        Method orig = class_getInstanceMethod([NSFileManager class], @selector(containerURLForSecurityApplicationGroupIdentifier:));
        Method swiz = class_getInstanceMethod([NSFileManager class], @selector(gg_containerURLForSecurityApplicationGroupIdentifier:));
        if (orig != NULL && swiz != NULL) {
            method_exchangeImplementations(orig, swiz);
        }
        return UIApplicationMain(argc, argv, @"Application", @"AppDelegate");
    }
}
"""
with open("Telegram/Telegram-iOS/main.m", "w", encoding="utf-8") as f:
    f.write(main_m)
print("Patched Telegram/Telegram-iOS/main.m with sideload App Group fallback.")

# 3) Disable iOS Game Mode / Apple Games overlay for sideloaded Metal builds
plist_path = "Telegram/Telegram-iOS/InfoBazel.plist"
subprocess.check_call(["plutil", "-replace", "LSSupportsGameMode", "-bool", "false", plist_path])
subprocess.check_call(["plutil", "-replace", "GCSupportsGameMode", "-bool", "false", plist_path])
subprocess.check_call(["plutil", "-replace", "LSApplicationCategoryType", "-string", "public.app-category.social-networking", plist_path])
print("Patched InfoBazel.plist to disable Game Mode.")

# 4a) AppDelegate.swift: unregister APNs in sideload fallback mode at ALL registration sites to avoid duplicate "You have a new message" pushes
replace_once(
    "submodules/TelegramUI/Sources/AppDelegate.swift",
    """        if #available(iOS 12.0, *) {
            UIApplication.shared.registerForRemoteNotifications()
        }""",
    """        if #available(iOS 12.0, *) {
            if getenv("GG_SIDELOAD_FALLBACK") != nil {
                UIApplication.shared.unregisterForRemoteNotifications()
            } else {
                UIApplication.shared.registerForRemoteNotifications()
            }
        }""",
    "sideload push registration (launch)",
)
replace_once(
    "submodules/TelegramUI/Sources/AppDelegate.swift",
    """        DispatchQueue.main.asyncAfter(deadline: DispatchTime.now() + 1.0, execute: {
            UIApplication.shared.registerForRemoteNotifications()
        })""",
    """        DispatchQueue.main.asyncAfter(deadline: DispatchTime.now() + 1.0, execute: {
            if getenv("GG_SIDELOAD_FALLBACK") == nil {
                UIApplication.shared.registerForRemoteNotifications()
            }
        })""",
    "sideload push registration (invalidation)",
)
replace_once(
    "submodules/TelegramUI/Sources/AppDelegate.swift",
    """                                Logger.shared.log("App \(self.episodeId)", "register for notifications: invoke registerForRemoteNotifications")
                                UIApplication.shared.registerForRemoteNotifications()""",
    """                                if getenv("GG_SIDELOAD_FALLBACK") != nil {
                                    UIApplication.shared.unregisterForRemoteNotifications()
                                } else {
                                    Logger.shared.log("App \(self.episodeId)", "register for notifications: invoke registerForRemoteNotifications")
                                    UIApplication.shared.registerForRemoteNotifications()
                                }""",
    "sideload push registration (authorized)",
)

# 4b) SharedWakeupManager.swift: silent audio background keep-alive + keep MTProto alive in background
wakeup_path = "submodules/TelegramUI/Sources/SharedWakeupManager.swift"
replace_once(
    wakeup_path,
    "    private var silenceAudioRenderer: MediaPlayerAudioRenderer?",
    "    private var silenceAudioRenderer: MediaPlayerAudioRenderer?\n    private var ggSilentKeepAlivePlayer: AVAudioPlayer?",
    "add ggSilentKeepAlivePlayer",
)
replace_once(
    wakeup_path,
    "        self.updateAccounts(hasTasks: hasTasksForBackgroundExtension, endTaskAfterTransactionsComplete: endTaskAfterTransactionsComplete)",
    "        self.ggUpdateSideloadKeepAlive()\n        self.updateAccounts(hasTasks: hasTasksForBackgroundExtension, endTaskAfterTransactionsComplete: endTaskAfterTransactionsComplete)",
    "call ggUpdateSideloadKeepAlive",
)
replace_once(
    wakeup_path,
    "        if self.inForeground || self.hasActiveAudioSession || self.isInBackgroundExtension || self.backgroundProcessingTaskId != nil || self.backgroundStoryProcessingTaskId != nil || hasBackgroundLocationTask || (hasTasks && self.currentExternalCompletion != nil) || self.activeExplicitExtensionTimer != nil || self.silenceAudioRenderer != nil {",
    "        let ggSideloadKeepAlive = getenv(\"GG_SIDELOAD_FALLBACK\") != nil\n        if self.inForeground || self.hasActiveAudioSession || self.isInBackgroundExtension || self.backgroundProcessingTaskId != nil || self.backgroundStoryProcessingTaskId != nil || hasBackgroundLocationTask || (hasTasks && self.currentExternalCompletion != nil) || self.activeExplicitExtensionTimer != nil || self.silenceAudioRenderer != nil || ggSideloadKeepAlive {",
    "keep transactions enabled in sideload background",
)
replace_once(
    wakeup_path,
    "                if (self.inForeground && primary) || !tasks.isEmpty || (self.activeExplicitExtensionTimer != nil && primary) {",
    "                if (self.inForeground && primary) || !tasks.isEmpty || (self.activeExplicitExtensionTimer != nil && primary) || ggSideloadKeepAlive {",
    "keep service task master in sideload background",
)

keep_alive_helper = """    private func ggUpdateSideloadKeepAlive() {
        guard getenv("GG_SIDELOAD_FALLBACK") != nil else {
            return
        }
        if !self.inForeground && !self.hasActiveAudioSession {
            if self.ggSilentKeepAlivePlayer == nil {
                var wav = Data(count: 44 + 16000)
                wav.withUnsafeMutableBytes { raw in
                    guard let ptr = raw.baseAddress?.assumingMemoryBound(to: UInt8.self) else { return }
                    let header: [UInt8] = [
                        0x52, 0x49, 0x46, 0x46,
                        0xa4, 0x3e, 0x00, 0x00,
                        0x57, 0x41, 0x56, 0x45,
                        0x66, 0x6d, 0x74, 0x20,
                        0x10, 0x00, 0x00, 0x00,
                        0x01, 0x00,
                        0x01, 0x00,
                        0x40, 0x1f, 0x00, 0x00,
                        0x80, 0x3e, 0x00, 0x00,
                        0x02, 0x00,
                        0x10, 0x00,
                        0x64, 0x61, 0x74, 0x61,
                        0x80, 0x3e, 0x00, 0x00
                    ]
                    for i in 0..<header.count {
                        ptr[i] = header[i]
                    }
                }
                let session = AVAudioSession.sharedInstance()
                let _ = try? session.setCategory(.playback, options: [.mixWithOthers])
                let _ = try? session.setActive(true)
                if let player = try? AVAudioPlayer(data: wav) {
                    player.numberOfLoops = -1
                    player.volume = 0.0
                    player.prepareToPlay()
                    player.play()
                    self.ggSilentKeepAlivePlayer = player
                }
            } else if let player = self.ggSilentKeepAlivePlayer, !player.isPlaying {
                let session = AVAudioSession.sharedInstance()
                let _ = try? session.setCategory(.playback, options: [.mixWithOthers])
                let _ = try? session.setActive(true)
                player.play()
            }
        } else if let player = self.ggSilentKeepAlivePlayer {
            player.stop()
            self.ggSilentKeepAlivePlayer = nil
        }
    }

    private func updateAccounts("""
replace_once(wakeup_path, "    private func updateAccounts(", keep_alive_helper, "add ggUpdateSideloadKeepAlive method")

# 4c) ApplicationContext.swift: deliver decrypted local UNUserNotificationCenter alerts in background
app_ctx_path = "submodules/TelegramUI/Sources/ApplicationContext.swift"
replace_once(app_ctx_path, "import Intents", "import Intents\nimport UserNotifications", "import UserNotifications")

old_end_exact = """                                    if let strongSelf = self {
                                        let chatController = ChatControllerImpl(context: strongSelf.context, chatLocation: chatLocation.asChatLocation, mode: .overlay(strongSelf.rootController))
                                        chatController.presentationArguments = ChatControllerOverlayPresentationData(expandData: expandData())
                                        (strongSelf.rootController.viewControllers.last as? ViewController)?.present(chatController, in: .window(.root), with: ChatControllerOverlayPresentationData(expandData: expandData()))
                                    }
                                }))
                            }
                        })
                    }
                }
            }
        }))"""

new_end_exact = """                                    if let strongSelf = self {
                                        let chatController = ChatControllerImpl(context: strongSelf.context, chatLocation: chatLocation.asChatLocation, mode: .overlay(strongSelf.rootController))
                                        chatController.presentationArguments = ChatControllerOverlayPresentationData(expandData: expandData())
                                        (strongSelf.rootController.viewControllers.last as? ViewController)?.present(chatController, in: .window(.root), with: ChatControllerOverlayPresentationData(expandData: expandData()))
                                    }
                                }))
                            }
                        })
                    }
                } else if getenv("GG_SIDELOAD_FALLBACK") != nil {
                    for (bgMessages, _, bgNotify, bgThreadData) in messageList {
                        guard bgNotify, let bgMessage = bgMessages.first, let bgPeer = bgMessage.peers[bgMessage.id.peerId] else {
                            continue
                        }
                        if GGNotificationFilter.inAppDecision(message: bgMessage, accountId: strongSelf.context.account.id) == .disabled {
                            continue
                        }
                        let bgMuted = bgMessage.attributes.contains(where: { attribute in
                            if let attribute = attribute as? NotificationInfoMessageAttribute {
                                return attribute.flags.contains(.muted)
                            } else {
                                return false
                            }
                        })
                        if bgMuted {
                            continue
                        }
                        if bgMessage.id.peerId == strongSelf.context.account.peerId && !bgMessage.flags.contains(.WasScheduled) {
                            continue
                        }
                        if let forwardInfo = bgMessage.forwardInfo, forwardInfo.flags.contains(.isImported) {
                            continue
                        }
                        let content = UNMutableNotificationContent()
                        if GGContentPrivacyHooks.hidesContent(accountId: strongSelf.context.account.id, peerId: bgMessage.id.peerId) {
                            content.title = "Ghostgram"
                            content.body = "Новое сообщение"
                        } else {
                            let chatTitle = EnginePeer(bgPeer).compactDisplayTitle
                            content.title = chatTitle.isEmpty ? "Ghostgram" : chatTitle
                            if let author = bgMessage.author, author.id != bgPeer.id {
                                let authorTitle = EnginePeer(author).compactDisplayTitle
                                if !authorTitle.isEmpty {
                                    content.subtitle = authorTitle
                                }
                            }
                            if !bgMessage.text.isEmpty {
                                content.body = bgMessage.text
                            } else if let media = bgMessage.media.first {
                                if media is TelegramMediaImage {
                                    content.body = "📷 Фото"
                                } else if let file = media as? TelegramMediaFile {
                                    if file.isVoice {
                                        content.body = "🎤 Голосовое сообщение"
                                    } else if file.isInstantVideo {
                                        content.body = "🎥 Видеосообщение"
                                    } else if file.isSticker {
                                        content.body = "🎨 Стикер"
                                    } else if file.isAnimated {
                                        content.body = "GIF"
                                    } else if file.isVideo {
                                        content.body = "🎥 Видео"
                                    } else if file.isMusic {
                                        content.body = "🎵 Аудио"
                                    } else {
                                        content.body = "📎 \\(file.fileName ?? "Файл")"
                                    }
                                } else if media is TelegramMediaMap {
                                    content.body = "📍 Геолокация"
                                } else if media is TelegramMediaContact {
                                    content.body = "👤 Контакт"
                                } else if media is TelegramMediaPoll {
                                    content.body = "📊 Опрос"
                                } else {
                                    content.body = "Новое сообщение"
                                }
                            } else {
                                content.body = "Новое сообщение"
                            }
                        }
                        content.sound = .default
                        content.threadIdentifier = "\\(bgMessage.id.peerId.toInt64())"
                        var userInfo: [AnyHashable: Any] = [
                            "peerId": bgMessage.id.peerId.toInt64(),
                            "accountId": strongSelf.context.account.id.int64
                        ]
                        if let _ = bgThreadData, let threadId = bgMessage.threadId {
                            userInfo["threadId"] = threadId
                        }
                        content.userInfo = userInfo
                        let req = UNNotificationRequest(
                            identifier: "gg-local-\\(bgMessage.id.peerId.toInt64())-\\(bgMessage.id.id)",
                            content: content,
                            trigger: nil
                        )
                        UNUserNotificationCenter.current().add(req, withCompletionHandler: nil)
                    }
                }
            }
        }))"""
replace_once(app_ctx_path, old_end_exact, new_end_exact, "sideload local background notifications")
