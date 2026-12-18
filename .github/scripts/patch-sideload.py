#!/usr/bin/env python3
"""Apply all sideload, battery-freeze, eco-pulse, rich-notification, swipe, backup, and updater patches."""
import os


def replace_once(path: str, old: str, new: str, label: str) -> None:
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    if new in text:
        print(f"Already patched ({label}): {path}")
        return
    if old not in text:
        raise RuntimeError(f"Pattern not found ({label}) in {path}")
    text = text.replace(old, new, 1)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"Patched ({label}): {path}")


# 1) Allow expired fake provisioning profiles in rules_apple plisttool
replace_once(
    "build-system/bazel-rules/rules_apple/tools/plisttool/plisttool.py",
    "if expire and expire < datetime.datetime.now():",
    "if False and expire and expire < datetime.datetime.now():",
    "allow expired fake profiles",
)

# 2) Sideload App Group fallback in main.m + set GG_SIDELOAD_FALLBACK=1 when triggered
main_m = r"""#import <UIKit/UIKit.h>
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
    NSURL *fallback = [[base URLByAppendingPathComponent:@"SideloadAppGroups" isDirectory:YES] URLByAppendingPathComponent:folder isDirectory:YES];
    [self createDirectoryAtURL:fallback withIntermediateDirectories:YES attributes:nil error:nil];
    return fallback;
}

@end

static void ggInstallSideloadAppGroupFallback(void) {
    Class cls = [NSFileManager class];
    Method original = class_getInstanceMethod(cls, @selector(containerURLForSecurityApplicationGroupIdentifier:));
    Method swizzled = class_getInstanceMethod(cls, @selector(gg_containerURLForSecurityApplicationGroupIdentifier:));
    if (original != NULL && swizzled != NULL) {
        method_exchangeImplementations(original, swizzled);
    }
}

int main(int argc, char *argv[]) {
    @autoreleasepool {
        ggInstallSideloadAppGroupFallback();
        return UIApplicationMain(argc, argv, @"Application", @"AppDelegate");
    }
}
"""
with open("Telegram/Telegram-iOS/main.m", "w", encoding="utf-8") as f:
    f.write(main_m)
print("Patched Telegram/Telegram-iOS/main.m with sideload App Group fallback.")

# 3) Write GGSideloadNotifications.swift and GGFullSettingsBackup.swift into submodules/TelegramUI/Sources/
gg_notif_swift = 'import Foundation\nimport UIKit\nimport Intents\nimport UserNotifications\nimport UniformTypeIdentifiers\nimport SwiftSignalKit\nimport Postbox\nimport TelegramCore\nimport TelegramUIPreferences\nimport AccountContext\nimport AppLock\nimport Display\nimport WebPBinding\nimport LottieBinding\nimport GZip\nimport ConvertOpusToAAC\nimport GGFeaturesShared\n\nfinal class GGSideloadBackgroundNotifier: @unchecked Sendable {\n    private static let maxAttachmentBytes: Int64 = 8 * 1024 * 1024\n\n    private struct DeliveredItem: Sendable {\n        let identifier: String\n        let peerIdValue: Int64\n        let namespace: Int32\n        let id: Int32\n    }\n\n    private enum MuteDecision: Sendable {\n        case allow(silent: Bool)\n        case drop\n    }\n\n    private final class AccountSubscription {\n        let account: Account\n        let messagesDisposable: Disposable\n        let reactionsDisposable: Disposable\n        let badgeDisposable: Disposable\n        let nameDisposable: Disposable\n        let readMessagesDisposable: Disposable\n        let watchedReadStatesDisposable = MetaDisposable()\n        var watchedPeers: Set<PeerId> = []\n        var unreadCount: Int32 = 0\n        var displayName: String = ""\n\n        init(\n            account: Account,\n            messagesDisposable: Disposable,\n            reactionsDisposable: Disposable,\n            badgeDisposable: Disposable,\n            nameDisposable: Disposable,\n            readMessagesDisposable: Disposable\n        ) {\n            self.account = account\n            self.messagesDisposable = messagesDisposable\n            self.reactionsDisposable = reactionsDisposable\n            self.badgeDisposable = badgeDisposable\n            self.nameDisposable = nameDisposable\n            self.readMessagesDisposable = readMessagesDisposable\n        }\n\n        func dispose() {\n            self.messagesDisposable.dispose()\n            self.reactionsDisposable.dispose()\n            self.badgeDisposable.dispose()\n            self.nameDisposable.dispose()\n            self.readMessagesDisposable.dispose()\n            self.watchedReadStatesDisposable.dispose()\n        }\n    }\n\n    private weak var sharedContext: SharedAccountContextImpl?\n    private weak var wakeupManager: SharedWakeupManager?\n    private let accountsDisposable = MetaDisposable()\n    private let lockStateDisposable = MetaDisposable()\n    private let pendingFetchDisposables = DisposableSet()\n    private let reconcileDisposables = DisposableSet()\n    private var reconcileTimer: SwiftSignalKit.Timer?\n\n    private var subscriptions: [AccountRecordId: AccountSubscription] = [:]\n    private var isAppLocked: Bool = false\n    private var hasDeliveredNotifications: Bool = true\n    private var lastSyncedBadgeCount: Int = -1\n    private var avatarCache: [PeerId: Data] = [:]\n    private var lastSoundTimeByPeer: [PeerId: CFAbsoluteTime] = [:]\n\n    init(sharedContext: SharedAccountContextImpl, appLockContext: AppLockContextImpl, wakeupManager: SharedWakeupManager? = nil) {\n        self.sharedContext = sharedContext\n        self.wakeupManager = wakeupManager\n\n        guard getenv("GG_SIDELOAD_FALLBACK") != nil else {\n            return\n        }\n\n        self.pruneOldAttachmentFiles()\n\n        self.lockStateDisposable.set((appLockContext.isPasscodeLocked\n        |> deliverOnMainQueue).start(next: { [weak self] locked in\n            self?.isAppLocked = locked\n        }))\n\n        self.accountsDisposable.set((sharedContext.activeAccountContexts\n        |> deliverOnMainQueue).start(next: { [weak self] _, accounts, _ in\n            guard let self else {\n                return\n            }\n            let activeIds = Set(accounts.map { $0.0 })\n            for existingId in Array(self.subscriptions.keys) where !activeIds.contains(existingId) {\n                self.subscriptions[existingId]?.dispose()\n                self.subscriptions.removeValue(forKey: existingId)\n            }\n            for (recordId, accountContext, _) in accounts where self.subscriptions[recordId] == nil {\n                self.subscribe(recordId: recordId, account: accountContext.account)\n            }\n        }))\n    }\n\n    deinit {\n        self.reconcileTimer?.invalidate()\n        self.accountsDisposable.dispose()\n        self.lockStateDisposable.dispose()\n        self.pendingFetchDisposables.dispose()\n        self.reconcileDisposables.dispose()\n        for sub in self.subscriptions.values {\n            sub.dispose()\n        }\n    }\n\n    private func attachmentsDirectoryURL() -> URL {\n        let dir = URL(fileURLWithPath: NSTemporaryDirectory(), isDirectory: true)\n            .appendingPathComponent("gg-notif-attachments", isDirectory: true)\n        let _ = try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)\n        return dir\n    }\n\n    private func pruneOldAttachmentFiles() {\n        let dir = self.attachmentsDirectoryURL()\n        Queue.concurrentDefaultQueue().async {\n            let fm = FileManager.default\n            guard let urls = try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: [.contentModificationDateKey], options: []) else {\n                return\n            }\n            let cutoff = Date().addingTimeInterval(-24 * 60 * 60)\n            for url in urls {\n                let mtime = (try? url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast\n                if mtime < cutoff {\n                    try? fm.removeItem(at: url)\n                }\n            }\n        }\n    }\n\n    private func subscribe(recordId: AccountRecordId, account: Account) {\n        let engine = TelegramEngine(account: account)\n\n        let messagesDisposable = (account.stateManager.notificationMessages\n        |> deliverOnMainQueue).start(next: { [weak self] messageList in\n            guard let self else {\n                return\n            }\n            self.handleIncomingMessages(recordId: recordId, account: account, messageList: messageList)\n        })\n\n        let reactionsDisposable = (account.stateManager.reactionNotifications\n        |> deliverOnMainQueue).start(next: { [weak self] reactions in\n            guard let self else {\n                return\n            }\n            self.handleIncomingReactions(recordId: recordId, account: account, reactions: reactions)\n        })\n\n        let badgeDisposable: Disposable\n        if let sharedContext = self.sharedContext {\n            badgeDisposable = (renderedTotalUnreadCount(accountManager: sharedContext.accountManager, engine: engine)\n            |> deliverOnMainQueue).start(next: { [weak self] count, _ in\n                guard let self else {\n                    return\n                }\n                self.subscriptions[recordId]?.unreadCount = count\n                self.syncAppIconBadge()\n                if self.hasDeliveredNotifications {\n                    self.scheduleReconcileDeliveredNotifications()\n                }\n            })\n        } else {\n            badgeDisposable = EmptyDisposable\n        }\n\n        let nameDisposable = (engine.data.subscribe(TelegramEngine.EngineData.Item.Peer.Peer(id: account.peerId))\n        |> deliverOnMainQueue).start(next: { [weak self] peer in\n            guard let self, let peer else {\n                return\n            }\n            self.subscriptions[recordId]?.displayName = peer.compactDisplayTitle\n        })\n\n        let readMessagesDisposable = (account.stateManager.appliedIncomingReadMessages\n        |> deliverOnMainQueue).start(next: { [weak self] _ in\n            guard let self, self.hasDeliveredNotifications else {\n                return\n            }\n            self.scheduleReconcileDeliveredNotifications()\n        })\n\n        self.subscriptions[recordId] = AccountSubscription(\n            account: account,\n            messagesDisposable: messagesDisposable,\n            reactionsDisposable: reactionsDisposable,\n            badgeDisposable: badgeDisposable,\n            nameDisposable: nameDisposable,\n            readMessagesDisposable: readMessagesDisposable\n        )\n        self.scheduleReconcileDeliveredNotifications()\n    }\n\n    private func trackNotifiedPeer(recordId: AccountRecordId, peerId: PeerId) {\n        self.hasDeliveredNotifications = true\n        guard let sub = self.subscriptions[recordId] else {\n            return\n        }\n        if sub.watchedPeers.insert(peerId).inserted {\n            self.refreshWatchedReadStates(recordId: recordId)\n        }\n    }\n\n    private func refreshWatchedReadStates(recordId: AccountRecordId) {\n        guard let sub = self.subscriptions[recordId] else {\n            return\n        }\n        if sub.watchedPeers.isEmpty {\n            sub.watchedReadStatesDisposable.set(nil)\n            return\n        }\n        let keys = sub.watchedPeers.map { PostboxViewKey.combinedReadState(peerId: $0, handleThreads: true) }\n        sub.watchedReadStatesDisposable.set((sub.account.postbox.combinedView(keys: keys)\n        |> deliverOnMainQueue).start(next: { [weak self] _ in\n            self?.scheduleReconcileDeliveredNotifications()\n        }))\n    }\n\n    private func scheduleReconcileDeliveredNotifications() {\n        self.reconcileTimer?.invalidate()\n        let timer = SwiftSignalKit.Timer(timeout: 0.6, repeat: false, completion: { [weak self] in\n            self?.reconcileDeliveredNotifications()\n        }, queue: Queue.mainQueue())\n        self.reconcileTimer = timer\n        timer.start()\n    }\n\n    private func reconcileDeliveredNotifications() {\n        self.reconcileTimer = nil\n        UNUserNotificationCenter.current().getDeliveredNotifications { [weak self] notifications in\n            var itemsByAccount: [Int64: [DeliveredItem]] = [:]\n            for n in notifications {\n                let info = n.request.content.userInfo\n                guard let peerIdNum = info["peerId"] as? NSNumber,\n                      let nsNum = info["messageId.namespace"] as? NSNumber,\n                      let idNum = info["messageId.id"] as? NSNumber else {\n                    continue\n                }\n                let accountIdVal = (info["accountId"] as? NSNumber)?.int64Value ?? 0\n                let item = DeliveredItem(\n                    identifier: n.request.identifier,\n                    peerIdValue: peerIdNum.int64Value,\n                    namespace: nsNum.int32Value,\n                    id: idNum.int32Value\n                )\n                itemsByAccount[accountIdVal, default: []].append(item)\n            }\n            Queue.mainQueue().async {\n                guard let self else {\n                    return\n                }\n                self.reconcileDeliveredItems(itemsByAccount: itemsByAccount)\n            }\n        }\n    }\n\n    private func reconcileDeliveredItems(itemsByAccount: [Int64: [DeliveredItem]]) {\n        if itemsByAccount.isEmpty {\n            self.hasDeliveredNotifications = false\n            for (recordId, sub) in self.subscriptions where !sub.watchedPeers.isEmpty {\n                sub.watchedPeers.removeAll()\n                self.refreshWatchedReadStates(recordId: recordId)\n            }\n            return\n        }\n\n        for (recordId, sub) in self.subscriptions {\n            let matchingItems: [DeliveredItem]\n            if let exact = itemsByAccount[sub.account.id.int64] {\n                matchingItems = exact\n            } else if self.subscriptions.count == 1, let fallback = itemsByAccount[0] {\n                matchingItems = fallback\n            } else {\n                matchingItems = []\n            }\n\n            if matchingItems.isEmpty {\n                if !sub.watchedPeers.isEmpty {\n                    sub.watchedPeers.removeAll()\n                    self.refreshWatchedReadStates(recordId: recordId)\n                }\n                continue\n            }\n\n            let disp = (sub.account.postbox.transaction { transaction -> ([String], Set<PeerId>) in\n                var toRemove: [String] = []\n                var remainingPeers = Set<PeerId>()\n                for item in matchingItems {\n                    let peerId = PeerId(item.peerIdValue)\n                    let readState = transaction.getCombinedPeerReadState(peerId)\n                    var isRead = false\n                    if let readState {\n                        if readState.count == 0 {\n                            isRead = true\n                        } else {\n                            for (stateNs, state) in readState.states where stateNs == item.namespace {\n                                switch state {\n                                case let .idBased(maxIncomingReadId, _, _, _, _):\n                                    if item.id <= maxIncomingReadId {\n                                        isRead = true\n                                    }\n                                case let .indexBased(maxIncomingReadIndex, _, _, _):\n                                    if item.id <= maxIncomingReadIndex.id.id {\n                                        isRead = true\n                                    }\n                                }\n                            }\n                        }\n                    } else {\n                        isRead = true\n                    }\n\n                    if isRead {\n                        toRemove.append(item.identifier)\n                    } else {\n                        remainingPeers.insert(peerId)\n                    }\n                }\n                return (toRemove, remainingPeers)\n            }\n            |> deliverOnMainQueue).start(next: { [weak self] toRemove, remainingPeers in\n                if !toRemove.isEmpty {\n                    UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: toRemove)\n                }\n                guard let self, let currentSub = self.subscriptions[recordId] else {\n                    return\n                }\n                if currentSub.watchedPeers != remainingPeers {\n                    currentSub.watchedPeers = remainingPeers\n                    self.refreshWatchedReadStates(recordId: recordId)\n                }\n                let anyRemaining = self.subscriptions.values.contains(where: { !$0.watchedPeers.isEmpty })\n                if !anyRemaining {\n                    self.hasDeliveredNotifications = false\n                }\n            })\n            self.reconcileDisposables.add(disp)\n        }\n    }\n\n    private func totalUnreadBadgeCount() -> Int {\n        var total: Int32 = 0\n        for sub in self.subscriptions.values {\n            total += max(0, sub.unreadCount)\n        }\n        return Int(total)\n    }\n\n    private func syncAppIconBadge() {\n        let count = self.totalUnreadBadgeCount()\n        guard count != self.lastSyncedBadgeCount else {\n            return\n        }\n        self.lastSyncedBadgeCount = count\n        if #available(iOS 16.0, *) {\n            UNUserNotificationCenter.current().setBadgeCount(count, withCompletionHandler: nil)\n        }\n    }\n\n    private func recipientAccountSuffix(for recordId: AccountRecordId) -> String {\n        guard self.subscriptions.count > 1,\n              let name = self.subscriptions[recordId]?.displayName,\n              !name.isEmpty else {\n            return ""\n        }\n        return " → \\(name)"\n    }\n\n    private func shouldPlaySound(for peerId: PeerId) -> Bool {\n        let now = CFAbsoluteTimeGetCurrent()\n        if let last = self.lastSoundTimeByPeer[peerId], (now - last) < 3.0 {\n            return false\n        }\n        self.lastSoundTimeByPeer[peerId] = now\n        return true\n    }\n\n    private static func isPeerMuted(\n        transaction: Transaction,\n        peer: Peer,\n        threadData: MessageHistoryThreadData?\n    ) -> Bool {\n        let nowTimestamp = Int32(Date().timeIntervalSince1970)\n        if let threadSettings = threadData?.notificationSettings {\n            switch threadSettings.muteState {\n            case .unmuted:\n                return false\n            case let .muted(until):\n                if until > nowTimestamp {\n                    return true\n                }\n            case .default:\n                break\n            }\n        }\n\n        let globalSettings = (transaction.getPreferencesEntry(key: PreferencesKeys.globalNotifications)?.get(GlobalNotificationSettings.self) ?? GlobalNotificationSettings.defaultSettings).effective\n        let defaultEnabled: Bool\n        if let channel = peer as? TelegramChannel {\n            if case .broadcast = channel.info {\n                defaultEnabled = globalSettings.channels.enabled\n            } else {\n                defaultEnabled = globalSettings.groupChats.enabled\n            }\n        } else if peer is TelegramGroup {\n            defaultEnabled = globalSettings.groupChats.enabled\n        } else {\n            defaultEnabled = globalSettings.privateChats.enabled\n        }\n\n        if let peerSettings = transaction.getPeerNotificationSettings(id: peer.id) as? TelegramPeerNotificationSettings {\n            switch peerSettings.muteState {\n            case .unmuted:\n                return false\n            case let .muted(until):\n                return until > nowTimestamp\n            case .default:\n                return !defaultEnabled\n            }\n        }\n        return !defaultEnabled\n    }\n\n    private static func evaluateMuteDecision(\n        transaction: Transaction,\n        message: Message,\n        peer: Peer,\n        threadData: MessageHistoryThreadData?,\n        isPersonalMentionOrReply: Bool,\n        isMessageSilent: Bool\n    ) -> MuteDecision {\n        let peerIsMuted = GGSideloadBackgroundNotifier.isPeerMuted(transaction: transaction, peer: peer, threadData: threadData)\n        if peerIsMuted {\n            // In muted chats/channels, only allow direct replies or @mentions.\n            guard isPersonalMentionOrReply else {\n                return .drop\n            }\n            // Respect explicit mute on the mentioning author as well.\n            if let author = message.author, author.id != peer.id {\n                if let authorSettings = transaction.getPeerNotificationSettings(id: author.id) as? TelegramPeerNotificationSettings,\n                   case let .muted(until) = authorSettings.muteState,\n                   until > Int32(Date().timeIntervalSince1970) {\n                    return .drop\n                }\n            }\n            return .allow(silent: isMessageSilent)\n        }\n        if isMessageSilent && !isPersonalMentionOrReply {\n            return .drop\n        }\n        return .allow(silent: isMessageSilent)\n    }\n\n    private func handleIncomingMessages(\n        recordId: AccountRecordId,\n        account: Account,\n        messageList: [([Message], PeerGroupId, Bool, MessageHistoryThreadData?)]\n    ) {\n        guard UIApplication.shared.applicationState != .active else {\n            return\n        }\n\n        for (messages, _, notify, threadData) in messageList {\n            guard let message = messages.first,\n                  let peer = message.peers[message.id.peerId] else {\n                continue\n            }\n\n            let isPersonalMentionOrReply = message.personal || message.attributes.contains(where: { $0 is ConsumablePersonalMentionMessageAttribute })\n            if !notify && !isPersonalMentionOrReply {\n                continue\n            }\n\n            let ggDecision = GGNotificationFilter.inAppDecision(message: message, accountId: account.id)\n            if ggDecision == .disabled {\n                continue\n            }\n\n            let isMessageSilent = message.attributes.contains(where: { attribute in\n                if let attr = attribute as? NotificationInfoMessageAttribute {\n                    return attr.flags.contains(.muted)\n                }\n                return false\n            })\n            if isMessageSilent && !isPersonalMentionOrReply {\n                continue\n            }\n\n            if message.id.peerId == account.peerId && !message.flags.contains(.WasScheduled) {\n                continue\n            }\n            if let forwardInfo = message.forwardInfo, forwardInfo.flags.contains(.isImported) {\n                continue\n            }\n            var skipAction = false\n            for media in message.media {\n                if let action = media as? TelegramMediaAction {\n                    if case .messageAutoremoveTimeoutUpdated = action.action {\n                        skipAction = true\n                    } else if case .conferenceCall = action.action {\n                        skipAction = true\n                    }\n                }\n            }\n            if skipAction {\n                continue\n            }\n\n            let checkDisp = (account.postbox.transaction { transaction -> MuteDecision in\n                return GGSideloadBackgroundNotifier.evaluateMuteDecision(\n                    transaction: transaction,\n                    message: message,\n                    peer: peer,\n                    threadData: threadData,\n                    isPersonalMentionOrReply: isPersonalMentionOrReply,\n                    isMessageSilent: isMessageSilent\n                )\n            }\n            |> deliverOnMainQueue).start(next: { [weak self] decision in\n                guard let self else {\n                    return\n                }\n                switch decision {\n                case .drop:\n                    return\n                case let .allow(silentFromMessage):\n                    let isSilentMode = silentFromMessage || ggDecision == .silent\n                    self.deliverIncomingMessageNotification(\n                        recordId: recordId,\n                        account: account,\n                        message: message,\n                        peer: peer,\n                        threadData: threadData,\n                        isSilentMode: isSilentMode\n                    )\n                }\n            })\n            self.pendingFetchDisposables.add(checkDisp)\n        }\n    }\n\n    private func deliverIncomingMessageNotification(\n        recordId: AccountRecordId,\n        account: Account,\n        message: Message,\n        peer: Peer,\n        threadData: MessageHistoryThreadData?,\n        isSilentMode: Bool\n    ) {\n        let hideContent = self.isAppLocked || GGContentPrivacyHooks.hidesContent(accountId: account.id, peerId: message.id.peerId)\n        let identifier = "m\\(message.id.peerId.toInt64()):\\(message.id.namespace):\\(message.id.id)"\n\n        var userInfo: [AnyHashable: Any] = [\n            "peerId": message.id.peerId.toInt64(),\n            "accountId": account.id.int64,\n            "messageId.namespace": message.id.namespace,\n            "messageId.id": message.id.id\n        ]\n        if let _ = threadData, let threadId = message.threadId {\n            userInfo["threadId"] = threadId\n        }\n\n        let categoryId = self.categoryIdentifier(for: peer)\n        let playSound = !isSilentMode && self.shouldPlaySound(for: message.id.peerId)\n        let badgeCount = max(1, self.totalUnreadBadgeCount())\n\n        if hideContent {\n            let content = UNMutableNotificationContent()\n            content.title = "Ghostgram" + self.recipientAccountSuffix(for: recordId)\n            content.body = "Новое сообщение"\n            content.sound = playSound ? .default : nil\n            content.badge = NSNumber(value: badgeCount)\n            content.threadIdentifier = "\\(message.id.peerId.toInt64())"\n            content.categoryIdentifier = "unknown"\n            content.userInfo = userInfo\n            let req = UNNotificationRequest(identifier: identifier, content: content, trigger: nil)\n            UNUserNotificationCenter.current().add(req, withCompletionHandler: nil)\n            self.trackNotifiedPeer(recordId: recordId, peerId: message.id.peerId)\n            return\n        }\n\n        var baseTitle = EnginePeer(peer).compactDisplayTitle\n        if baseTitle.isEmpty {\n            baseTitle = "Ghostgram"\n        }\n        if let threadTitle = threadData?.info.title, !threadTitle.isEmpty {\n            baseTitle = "\\(baseTitle) · \\(threadTitle)"\n        }\n        let displayTitle = baseTitle + self.recipientAccountSuffix(for: recordId)\n\n        var subtitle = ""\n        if let author = message.author, author.id != peer.id {\n            subtitle = EnginePeer(author).compactDisplayTitle\n        }\n\n        let bodyText = self.formatMessageBody(message)\n        let allowMediaAttachment = !message.hidesMediaInNotifications\n\n        self.resolveAvatarPngData(account: account, peer: peer) { [weak self] avatarData in\n            guard let self else {\n                return\n            }\n            let deliver: (UNNotificationAttachment?, Bool) -> Void = { attachment, silentUpdate in\n                let content = UNMutableNotificationContent()\n                content.title = displayTitle\n                if !subtitle.isEmpty {\n                    content.subtitle = subtitle\n                }\n                content.body = bodyText\n                content.sound = (!silentUpdate && playSound) ? .default : nil\n                content.badge = NSNumber(value: badgeCount)\n                content.threadIdentifier = "\\(message.id.peerId.toInt64())"\n                content.categoryIdentifier = categoryId\n                content.userInfo = userInfo\n                if let attachment {\n                    content.attachments = [attachment]\n                }\n\n                let finalContent = self.applyCommunicationIntent(\n                    content: content,\n                    peerId: message.id.peerId,\n                    donatedName: baseTitle,\n                    displayedName: displayTitle,\n                    body: bodyText,\n                    avatarPngData: avatarData\n                )\n                let req = UNNotificationRequest(identifier: identifier, content: finalContent, trigger: nil)\n                UNUserNotificationCenter.current().add(req, withCompletionHandler: nil)\n                self.trackNotifiedPeer(recordId: recordId, peerId: message.id.peerId)\n            }\n\n            if allowMediaAttachment {\n                self.resolveMediaAttachment(\n                    account: account,\n                    message: message,\n                    initialDeliver: { attachment in\n                        deliver(attachment, false)\n                    },\n                    upgradedDeliver: { upgradedAttachment in\n                        deliver(upgradedAttachment, true)\n                    }\n                )\n            } else {\n                deliver(nil, false)\n            }\n        }\n    }\n\n    private func handleIncomingReactions(\n        recordId: AccountRecordId,\n        account: Account,\n        reactions: [(reactionAuthor: Peer, reaction: MessageReaction.Reaction, message: Message, timestamp: Int32)]\n    ) {\n        guard UIApplication.shared.applicationState != .active else {\n            return\n        }\n\n        for item in reactions {\n            if item.reactionAuthor.id == account.peerId {\n                continue\n            }\n            let message = item.message\n            guard let chatPeer = message.peers[message.id.peerId] else {\n                continue\n            }\n            if GGNotificationFilter.inAppDecision(message: message, accountId: account.id) == .disabled {\n                continue\n            }\n\n            let checkDisp = (account.postbox.transaction { transaction -> Bool in\n                let globalReactions = (transaction.getPreferencesEntry(key: PreferencesKeys.globalNotifications)?.get(GlobalNotificationSettings.self) ?? GlobalNotificationSettings.defaultSettings).effective.reactionSettings\n                if case .nobody = globalReactions.messages {\n                    return false\n                }\n                // Drop reactions from muted channels/groups to avoid background noise.\n                if GGSideloadBackgroundNotifier.isPeerMuted(transaction: transaction, peer: chatPeer, threadData: nil) {\n                    return false\n                }\n                return true\n            }\n            |> deliverOnMainQueue).start(next: { [weak self] allowed in\n                guard let self, allowed else {\n                    return\n                }\n                self.deliverIncomingReactionNotification(recordId: recordId, account: account, item: item, chatPeer: chatPeer)\n            })\n            self.pendingFetchDisposables.add(checkDisp)\n        }\n    }\n\n    private func deliverIncomingReactionNotification(\n        recordId: AccountRecordId,\n        account: Account,\n        item: (reactionAuthor: Peer, reaction: MessageReaction.Reaction, message: Message, timestamp: Int32),\n        chatPeer: Peer\n    ) {\n        let message = item.message\n        let emoji: String\n        switch item.reaction {\n        case let .builtin(value):\n            emoji = value\n        case .custom:\n            emoji = "✨"\n        case .stars:\n            emoji = "⭐️"\n        }\n\n        let hideContent = self.isAppLocked || GGContentPrivacyHooks.hidesContent(accountId: account.id, peerId: message.id.peerId)\n        let identifier = "r\\(message.id.peerId.toInt64()):\\(message.id.id):\\(item.reactionAuthor.id.toInt64())"\n        let userInfo: [AnyHashable: Any] = [\n            "peerId": message.id.peerId.toInt64(),\n            "accountId": account.id.int64,\n            "messageId.namespace": message.id.namespace,\n            "messageId.id": message.id.id\n        ]\n        let playSound = self.shouldPlaySound(for: message.id.peerId)\n\n        if hideContent {\n            let content = UNMutableNotificationContent()\n            content.title = "Ghostgram" + self.recipientAccountSuffix(for: recordId)\n            content.body = "Новая реакция"\n            content.sound = playSound ? .default : nil\n            content.threadIdentifier = "\\(message.id.peerId.toInt64())"\n            content.categoryIdentifier = "t"\n            content.userInfo = userInfo\n            let req = UNNotificationRequest(identifier: identifier, content: content, trigger: nil)\n            UNUserNotificationCenter.current().add(req, withCompletionHandler: nil)\n            self.trackNotifiedPeer(recordId: recordId, peerId: message.id.peerId)\n            return\n        }\n\n        let authorName = EnginePeer(item.reactionAuthor).compactDisplayTitle\n        let chatTitle = EnginePeer(chatPeer).compactDisplayTitle\n        let baseTitle = (chatPeer.id == item.reactionAuthor.id || chatTitle.isEmpty) ? authorName : chatTitle\n        let displayTitle = (baseTitle.isEmpty ? "Ghostgram" : baseTitle) + self.recipientAccountSuffix(for: recordId)\n\n        let snippet: String\n        if !message.text.isEmpty {\n            let trimmed = message.text.trimmingCharacters(in: .whitespacesAndNewlines)\n            if trimmed.count > 48 {\n                snippet = String(trimmed.prefix(48)) + "…"\n            } else {\n                snippet = trimmed\n            }\n        } else {\n            snippet = self.formatMessageBody(message)\n        }\n\n        let bodyText: String\n        if chatPeer.id == item.reactionAuthor.id {\n            bodyText = "\\(emoji) отреагировал(а) на «\\(snippet)»"\n        } else {\n            bodyText = "\\(authorName): \\(emoji) на «\\(snippet)»"\n        }\n\n        self.resolveAvatarPngData(account: account, peer: item.reactionAuthor) { [weak self] avatarData in\n            guard let self else {\n                return\n            }\n            let content = UNMutableNotificationContent()\n            content.title = displayTitle\n            content.body = bodyText\n            content.sound = playSound ? .default : nil\n            content.threadIdentifier = "\\(message.id.peerId.toInt64())"\n            content.categoryIdentifier = "t"\n            content.userInfo = userInfo\n\n            let finalContent = self.applyCommunicationIntent(\n                content: content,\n                peerId: item.reactionAuthor.id,\n                donatedName: baseTitle,\n                displayedName: displayTitle,\n                body: bodyText,\n                avatarPngData: avatarData\n            )\n            let req = UNNotificationRequest(identifier: identifier, content: finalContent, trigger: nil)\n            UNUserNotificationCenter.current().add(req, withCompletionHandler: nil)\n            self.trackNotifiedPeer(recordId: recordId, peerId: message.id.peerId)\n        }\n    }\n\n    private func categoryIdentifier(for peer: Peer) -> String {\n        if let channel = peer as? TelegramChannel {\n            if case .broadcast = channel.info {\n                return "c"\n            }\n            return "gr"\n        }\n        if peer is TelegramGroup {\n            return "gr"\n        }\n        return "r"\n    }\n\n    private func formatDuration(_ seconds: Int) -> String {\n        let clamped = max(0, seconds)\n        let mins = clamped / 60\n        let secs = clamped % 60\n        return String(format: "%d:%02d", mins, secs)\n    }\n\n    private func formatMessageBody(_ message: Message) -> String {\n        let caption = message.text.trimmingCharacters(in: .whitespacesAndNewlines)\n        guard let media = message.media.first else {\n            return caption.isEmpty ? "Новое сообщение" : caption\n        }\n\n        if media is TelegramMediaImage {\n            return caption.isEmpty ? "📷 Фото" : "📷 \\(caption)"\n        }\n        if let file = media as? TelegramMediaFile {\n            if file.isVoice {\n                var dur = 0\n                for attr in file.attributes {\n                    if case let .Audio(_, duration, _, _, _) = attr {\n                        dur = duration\n                        break\n                    }\n                }\n                return dur > 0 ? "🎤 Голосовое сообщение (\\(self.formatDuration(dur)))" : "🎤 Голосовое сообщение"\n            }\n            if file.isInstantVideo {\n                var dur = 0\n                for attr in file.attributes {\n                    if case let .Video(duration, _, _, _, _, _) = attr {\n                        dur = Int(duration.rounded())\n                        break\n                    }\n                }\n                return dur > 0 ? "🎥 Видеосообщение (\\(self.formatDuration(dur)))" : "🎥 Видеосообщение"\n            }\n            if file.isSticker {\n                var emoji = ""\n                for attr in file.attributes {\n                    if case let .Sticker(displayText, _, _) = attr {\n                        emoji = displayText\n                        break\n                    }\n                }\n                return emoji.isEmpty ? "🎨 Стикер" : "\\(emoji) Стикер"\n            }\n            if file.isAnimated {\n                return caption.isEmpty ? "GIF" : "GIF · \\(caption)"\n            }\n            if file.isVideo {\n                return caption.isEmpty ? "🎥 Видео" : "🎥 \\(caption)"\n            }\n            if file.isMusic {\n                var title: String?\n                for attr in file.attributes {\n                    if case let .Audio(_, _, audioTitle, _, _) = attr {\n                        title = audioTitle\n                        break\n                    }\n                }\n                let label = (title?.isEmpty == false) ? title! : (file.fileName ?? "Аудио")\n                return caption.isEmpty ? "🎵 \\(label)" : "🎵 \\(label) · \\(caption)"\n            }\n            let fileLabel = file.fileName ?? "Файл"\n            return caption.isEmpty ? "📎 \\(fileLabel)" : "📎 \\(caption)"\n        }\n        if media is TelegramMediaMap {\n            return "📍 Геолокация"\n        }\n        if media is TelegramMediaContact {\n            return "👤 Контакт"\n        }\n        if let poll = media as? TelegramMediaPoll {\n            return "📊 \\(poll.text)"\n        }\n        return caption.isEmpty ? "Новое сообщение" : caption\n    }\n\n    private func applyCommunicationIntent(\n        content: UNMutableNotificationContent,\n        peerId: PeerId,\n        donatedName: String,\n        displayedName: String,\n        body: String,\n        avatarPngData: Data?\n    ) -> UNNotificationContent {\n        guard #available(iOS 15.0, *) else {\n            return content\n        }\n        let senderImage: INImage? = avatarPngData.map { INImage(imageData: $0) }\n\n        func buildIntent(name: String) -> INSendMessageIntent {\n            var components = PersonNameComponents()\n            components.nickname = name\n            let senderPerson = INPerson(\n                personHandle: INPersonHandle(value: "\\(peerId.toInt64())", type: .unknown),\n                nameComponents: components,\n                displayName: name,\n                image: senderImage,\n                contactIdentifier: nil,\n                customIdentifier: "\\(peerId.toInt64())",\n                isMe: false,\n                suggestionType: .none\n            )\n            let mePerson = INPerson(\n                personHandle: INPersonHandle(value: "0", type: .unknown),\n                nameComponents: nil,\n                displayName: nil,\n                image: nil,\n                contactIdentifier: nil,\n                customIdentifier: nil,\n                isMe: true,\n                suggestionType: .none\n            )\n            let intent = INSendMessageIntent(\n                recipients: [mePerson],\n                outgoingMessageType: .outgoingMessageText,\n                content: body,\n                speakableGroupName: INSpeakableString(spokenPhrase: name),\n                conversationIdentifier: "\\(peerId.toInt64())",\n                serviceName: nil,\n                sender: senderPerson,\n                attachments: nil\n            )\n            if let senderImage {\n                intent.setImage(senderImage, forParameterNamed: \\.sender)\n            }\n            return intent\n        }\n\n        let donatedIntent = buildIntent(name: donatedName)\n        let interaction = INInteraction(intent: donatedIntent, response: nil)\n        interaction.direction = .incoming\n        interaction.donate(completion: nil)\n\n        let displayedIntent = (displayedName == donatedName) ? donatedIntent : buildIntent(name: displayedName)\n        if let updated = try? content.updating(from: displayedIntent) {\n            return updated\n        }\n        return content\n    }\n\n    private func resolveAvatarPngData(account: Account, peer: Peer, completion: @escaping (Data?) -> Void) {\n        if let cached = self.avatarCache[peer.id] {\n            completion(cached)\n            return\n        }\n\n        let mediaBox = account.postbox.mediaBox\n        if let rep = smallestImageRepresentation(peer.profileImageRepresentations) {\n            if let path = mediaBox.completedResourcePath(rep.resource),\n               let pngData = self.renderCircularAvatar(fromFilePath: path) {\n                self.storeCachedAvatar(pngData, for: peer.id)\n                completion(pngData)\n                return\n            }\n\n            if let peerRef = PeerReference(peer) {\n                let workerLease = self.wakeupManager?.ggBeginNotificationFetchLease(accountId: account.id)\n                let fetchDisp = fetchedMediaResource(\n                    mediaBox: mediaBox,\n                    userLocation: .other,\n                    userContentType: .avatar,\n                    reference: .avatar(peer: peerRef, resource: rep.resource),\n                    statsCategory: .generic\n                ).start()\n\n                let dataDisp = MetaDisposable()\n                let fallbackLetters = peer.displayLetters\n                let peerId = peer.id\n\n                dataDisp.set((mediaBox.resourceData(rep.resource)\n                |> filter { $0.complete }\n                |> take(1)\n                |> map { Optional($0.path) }\n                |> timeout(1.5, queue: .mainQueue(), alternate: .single(nil))\n                |> deliverOnMainQueue).start(next: { [weak self] path in\n                    fetchDisp.dispose()\n                    workerLease?.dispose()\n                    guard let self else {\n                        completion(nil)\n                        return\n                    }\n                    if let path, let pngData = self.renderCircularAvatar(fromFilePath: path) {\n                        self.storeCachedAvatar(pngData, for: peerId)\n                        completion(pngData)\n                    } else {\n                        completion(self.renderInitialsAvatar(letters: fallbackLetters, peerId: peerId))\n                    }\n                }))\n                self.pendingFetchDisposables.add(dataDisp)\n                return\n            }\n        }\n\n        completion(self.renderInitialsAvatar(letters: peer.displayLetters, peerId: peer.id))\n    }\n\n    // MARK: - Rich Media Attachments (Photos, Round Videos / Кружки, Voice, Stickers, GIFs)\n\n    private func resolveMediaAttachment(\n        account: Account,\n        message: Message,\n        initialDeliver: @escaping (UNNotificationAttachment?) -> Void,\n        upgradedDeliver: @escaping (UNNotificationAttachment) -> Void\n    ) {\n        if let photoMedia = message.media.first(where: { $0 is TelegramMediaImage }) as? TelegramMediaImage {\n            self.resolvePhotoAttachment(account: account, message: message, image: photoMedia, completion: initialDeliver)\n            return\n        }\n\n        guard let file = message.media.first(where: { $0 is TelegramMediaFile }) as? TelegramMediaFile else {\n            initialDeliver(nil)\n            return\n        }\n\n        let fileSize = file.size ?? 0\n        let withinSizeCap = fileSize >= 0 && fileSize <= GGSideloadBackgroundNotifier.maxAttachmentBytes\n\n        if file.isInstantVideo && withinSizeCap {\n            self.resolveInstantVideoAttachment(\n                account: account,\n                message: message,\n                file: file,\n                initialDeliver: initialDeliver,\n                upgradedDeliver: upgradedDeliver\n            )\n            return\n        }\n\n        if file.isVoice && withinSizeCap {\n            self.resolveVoiceAttachment(account: account, message: message, file: file, completion: initialDeliver)\n            return\n        }\n\n        if file.isStaticSticker && withinSizeCap {\n            self.resolveStaticStickerAttachment(account: account, message: message, file: file, completion: initialDeliver)\n            return\n        }\n\n        if file.isAnimatedSticker && withinSizeCap {\n            self.resolveAnimatedStickerAttachment(account: account, message: message, file: file, completion: initialDeliver)\n            return\n        }\n\n        if (file.isAnimated || file.isVideo) && file.mimeType.lowercased() == "video/mp4" && fileSize > 0 && withinSizeCap {\n            self.resolveMp4Attachment(\n                account: account,\n                message: message,\n                file: file,\n                identifier: file.isAnimated ? "gif" : "video",\n                timeoutSeconds: 3.0,\n                completion: { [weak self] attachment in\n                    if let attachment {\n                        initialDeliver(attachment)\n                    } else if let self, let preview = file.previewRepresentations.first {\n                        self.resolveFilePreviewImageAttachment(account: account, message: message, file: file, preview: preview, completion: initialDeliver)\n                    } else {\n                        initialDeliver(nil)\n                    }\n                }\n            )\n            return\n        }\n\n        if (file.isVideo || file.isVideoSticker || file.isAnimated), let preview = file.previewRepresentations.first {\n            self.resolveFilePreviewImageAttachment(account: account, message: message, file: file, preview: preview, completion: initialDeliver)\n            return\n        }\n\n        initialDeliver(nil)\n    }\n\n    private func fetchFileResourcePath(\n        account: Account,\n        message: Message,\n        file: TelegramMediaFile,\n        resource: MediaResource,\n        contentType: MediaResourceUserContentType,\n        statsCategory: MediaResourceStatsCategory,\n        timeoutSeconds: Double,\n        completion: @escaping (String?) -> Void\n    ) {\n        let mediaBox = account.postbox.mediaBox\n        if let completed = mediaBox.completedResourcePath(resource) {\n            completion(completed)\n            return\n        }\n\n        let workerLease = self.wakeupManager?.ggBeginNotificationFetchLease(accountId: account.id)\n        let fetchDisp = fetchedMediaResource(\n            mediaBox: mediaBox,\n            userLocation: .peer(message.id.peerId),\n            userContentType: contentType,\n            reference: .media(media: .message(message: MessageReference(message), media: file), resource: resource),\n            statsCategory: statsCategory\n        ).start()\n\n        let dataDisp = MetaDisposable()\n        dataDisp.set((mediaBox.resourceData(resource)\n        |> filter { $0.complete }\n        |> take(1)\n        |> map { Optional($0.path) }\n        |> timeout(timeoutSeconds, queue: .mainQueue(), alternate: .single(nil))\n        |> deliverOnMainQueue).start(next: { path in\n            fetchDisp.dispose()\n            workerLease?.dispose()\n            completion(path)\n        }))\n        self.pendingFetchDisposables.add(dataDisp)\n    }\n\n    private func resolveInstantVideoAttachment(\n        account: Account,\n        message: Message,\n        file: TelegramMediaFile,\n        initialDeliver: @escaping (UNNotificationAttachment?) -> Void,\n        upgradedDeliver: @escaping (UNNotificationAttachment) -> Void\n    ) {\n        let mediaBox = account.postbox.mediaBox\n        if let completed = mediaBox.completedResourcePath(file.resource) {\n            initialDeliver(self.makeVideoAttachment(fromFilePath: completed, identifier: "video-note"))\n            return\n        }\n\n        let workerLease = self.wakeupManager?.ggBeginNotificationFetchLease(accountId: account.id)\n        let fetchDisp = fetchedMediaResource(\n            mediaBox: mediaBox,\n            userLocation: .peer(message.id.peerId),\n            userContentType: .video,\n            reference: .media(media: .message(message: MessageReference(message), media: file), resource: file.resource),\n            statsCategory: .video\n        ).start()\n\n        var didInitialDeliver = false\n        let initialFallbackTimer = SwiftSignalKit.Timer(timeout: 3.5, repeat: false, completion: { [weak self] in\n            guard !didInitialDeliver else {\n                return\n            }\n            didInitialDeliver = true\n            guard let self else {\n                initialDeliver(nil)\n                return\n            }\n            if let preview = file.previewRepresentations.first,\n               let previewPath = mediaBox.completedResourcePath(preview.resource) {\n                initialDeliver(self.makeImageAttachment(fromFilePath: previewPath, ext: "jpg"))\n            } else {\n                initialDeliver(nil)\n            }\n        }, queue: Queue.mainQueue())\n        initialFallbackTimer.start()\n\n        let dataDisp = MetaDisposable()\n        dataDisp.set((mediaBox.resourceData(file.resource)\n        |> filter { $0.complete }\n        |> take(1)\n        |> map { Optional($0.path) }\n        |> timeout(8.0, queue: .mainQueue(), alternate: .single(nil))\n        |> deliverOnMainQueue).start(next: { [weak self] path in\n            initialFallbackTimer.invalidate()\n            fetchDisp.dispose()\n            workerLease?.dispose()\n            guard let self else {\n                if !didInitialDeliver {\n                    didInitialDeliver = true\n                    initialDeliver(nil)\n                }\n                return\n            }\n            if let path, let videoAttachment = self.makeVideoAttachment(fromFilePath: path, identifier: "video-note") {\n                if !didInitialDeliver {\n                    didInitialDeliver = true\n                    initialDeliver(videoAttachment)\n                } else {\n                    upgradedDeliver(videoAttachment)\n                }\n            } else if !didInitialDeliver {\n                didInitialDeliver = true\n                if let preview = file.previewRepresentations.first {\n                    self.resolveFilePreviewImageAttachment(account: account, message: message, file: file, preview: preview, completion: initialDeliver)\n                } else {\n                    initialDeliver(nil)\n                }\n            }\n        }))\n        self.pendingFetchDisposables.add(dataDisp)\n    }\n\n    private func resolveMp4Attachment(\n        account: Account,\n        message: Message,\n        file: TelegramMediaFile,\n        identifier: String,\n        timeoutSeconds: Double,\n        completion: @escaping (UNNotificationAttachment?) -> Void\n    ) {\n        self.fetchFileResourcePath(\n            account: account,\n            message: message,\n            file: file,\n            resource: file.resource,\n            contentType: .video,\n            statsCategory: .video,\n            timeoutSeconds: timeoutSeconds\n        ) { [weak self] path in\n            guard let self, let path else {\n                completion(nil)\n                return\n            }\n            completion(self.makeVideoAttachment(fromFilePath: path, identifier: identifier))\n        }\n    }\n\n    private func resolveVoiceAttachment(\n        account: Account,\n        message: Message,\n        file: TelegramMediaFile,\n        completion: @escaping (UNNotificationAttachment?) -> Void\n    ) {\n        self.fetchFileResourcePath(\n            account: account,\n            message: message,\n            file: file,\n            resource: file.resource,\n            contentType: .audio,\n            statsCategory: .audio,\n            timeoutSeconds: 3.5\n        ) { [weak self] path in\n            guard let self, let path else {\n                completion(nil)\n                return\n            }\n            let dst = self.attachmentsDirectoryURL().appendingPathComponent("\\(UUID().uuidString).m4a")\n            let convertDisp = (convertOpusToAAC(sourcePath: path, allocateTempFile: {\n                return dst.path\n            })\n            |> timeout(3.0, queue: .concurrentDefaultQueue(), alternate: .single(nil))\n            |> deliverOnMainQueue).start(next: { convertedPath in\n                guard let convertedPath else {\n                    let _ = try? FileManager.default.removeItem(at: dst)\n                    completion(nil)\n                    return\n                }\n                let url = URL(fileURLWithPath: convertedPath)\n                var options: [AnyHashable: Any]? = nil\n                if #available(iOS 14.0, *) {\n                    options = [UNNotificationAttachmentOptionsTypeHintKey: UTType.mpeg4Audio.identifier]\n                }\n                if let attachment = try? UNNotificationAttachment(identifier: "voice", url: url, options: options) {\n                    completion(attachment)\n                } else {\n                    let _ = try? FileManager.default.removeItem(at: url)\n                    completion(nil)\n                }\n            })\n            self.pendingFetchDisposables.add(convertDisp)\n        }\n    }\n\n    private func resolveStaticStickerAttachment(\n        account: Account,\n        message: Message,\n        file: TelegramMediaFile,\n        completion: @escaping (UNNotificationAttachment?) -> Void\n    ) {\n        self.fetchFileResourcePath(\n            account: account,\n            message: message,\n            file: file,\n            resource: file.resource,\n            contentType: .sticker,\n            statsCategory: .generic,\n            timeoutSeconds: 2.0\n        ) { [weak self] path in\n            guard let self, let path else {\n                completion(nil)\n                return\n            }\n            Queue.concurrentDefaultQueue().async {\n                var attachment: UNNotificationAttachment? = nil\n                if let data = try? Data(contentsOf: URL(fileURLWithPath: path)),\n                   let image = WebP.convert(fromWebP: data),\n                   let pngData = image.pngData() {\n                    attachment = self.makeImageAttachment(fromData: pngData, ext: "png", identifier: "sticker")\n                }\n                Queue.mainQueue().async {\n                    completion(attachment)\n                }\n            }\n        }\n    }\n\n    private func resolveAnimatedStickerAttachment(\n        account: Account,\n        message: Message,\n        file: TelegramMediaFile,\n        completion: @escaping (UNNotificationAttachment?) -> Void\n    ) {\n        self.fetchFileResourcePath(\n            account: account,\n            message: message,\n            file: file,\n            resource: file.resource,\n            contentType: .sticker,\n            statsCategory: .generic,\n            timeoutSeconds: 2.0\n        ) { [weak self] path in\n            guard let self, let path else {\n                completion(nil)\n                return\n            }\n            Queue.concurrentDefaultQueue().async {\n                var attachment: UNNotificationAttachment? = nil\n                if let rawData = try? Data(contentsOf: URL(fileURLWithPath: path)) {\n                    let data = TGGUnzipData(rawData, 512 * 1024) ?? rawData\n                    if let instance = makeLottieInstance(data: data, fitzModifier: .none, colorReplacements: nil),\n                       let ctx = DrawingContext(size: CGSize(width: 256.0, height: 256.0), scale: 1.0, clear: true) {\n                        instance.renderFrame(\n                            with: 0,\n                            into: ctx.bytes.assumingMemoryBound(to: UInt8.self),\n                            width: Int32(ctx.size.width * ctx.scale),\n                            height: Int32(ctx.size.height * ctx.scale),\n                            bytesPerRow: Int32(ctx.bytesPerRow)\n                        )\n                        if let image = ctx.generateImage(), let pngData = image.pngData() {\n                            attachment = self.makeImageAttachment(fromData: pngData, ext: "png", identifier: "sticker")\n                        }\n                    }\n                }\n                Queue.mainQueue().async {\n                    completion(attachment)\n                }\n            }\n        }\n    }\n\n    private func resolveFilePreviewImageAttachment(\n        account: Account,\n        message: Message,\n        file: TelegramMediaFile,\n        preview: TelegramMediaImageRepresentation,\n        completion: @escaping (UNNotificationAttachment?) -> Void\n    ) {\n        self.fetchFileResourcePath(\n            account: account,\n            message: message,\n            file: file,\n            resource: preview.resource,\n            contentType: .image,\n            statsCategory: .image,\n            timeoutSeconds: 1.5\n        ) { [weak self] path in\n            guard let self, let path else {\n                completion(nil)\n                return\n            }\n            completion(self.makeImageAttachment(fromFilePath: path, ext: "jpg"))\n        }\n    }\n\n    private func resolvePhotoAttachment(\n        account: Account,\n        message: Message,\n        image: TelegramMediaImage,\n        completion: @escaping (UNNotificationAttachment?) -> Void\n    ) {\n        let sorted = image.representations.sorted { $0.dimensions.width < $1.dimensions.width }\n        let chosen = sorted.first(where: { $0.dimensions.width >= 320 }) ?? largestImageRepresentation(image.representations) ?? smallestImageRepresentation(image.representations)\n        guard let rep = chosen else {\n            completion(nil)\n            return\n        }\n\n        let mediaBox = account.postbox.mediaBox\n        if let path = mediaBox.completedResourcePath(rep.resource) {\n            completion(self.makeImageAttachment(fromFilePath: path, ext: "jpg"))\n            return\n        }\n\n        let workerLease = self.wakeupManager?.ggBeginNotificationFetchLease(accountId: account.id)\n        let fetchDisp = fetchedMediaResource(\n            mediaBox: mediaBox,\n            userLocation: .peer(message.id.peerId),\n            userContentType: .image,\n            reference: .media(media: .message(message: MessageReference(message), media: image), resource: rep.resource),\n            statsCategory: .image\n        ).start()\n\n        let dataDisp = MetaDisposable()\n        dataDisp.set((mediaBox.resourceData(rep.resource)\n        |> filter { $0.complete }\n        |> take(1)\n        |> map { Optional($0.path) }\n        |> timeout(1.5, queue: .mainQueue(), alternate: .single(nil))\n        |> deliverOnMainQueue).start(next: { [weak self] path in\n            fetchDisp.dispose()\n            workerLease?.dispose()\n            guard let self, let path else {\n                completion(nil)\n                return\n            }\n            completion(self.makeImageAttachment(fromFilePath: path, ext: "jpg"))\n        }))\n        self.pendingFetchDisposables.add(dataDisp)\n    }\n\n    private func makeImageAttachment(fromFilePath path: String, ext: String) -> UNNotificationAttachment? {\n        let dst = self.attachmentsDirectoryURL().appendingPathComponent("\\(UUID().uuidString).\\(ext)")\n        do {\n            try FileManager.default.copyItem(at: URL(fileURLWithPath: path), to: dst)\n            return try UNNotificationAttachment(identifier: "img", url: dst, options: nil)\n        } catch {\n            let _ = try? FileManager.default.removeItem(at: dst)\n            return nil\n        }\n    }\n\n    private func makeImageAttachment(fromData data: Data, ext: String, identifier: String) -> UNNotificationAttachment? {\n        let dst = self.attachmentsDirectoryURL().appendingPathComponent("\\(UUID().uuidString).\\(ext)")\n        do {\n            try data.write(to: dst, options: .atomic)\n            return try UNNotificationAttachment(identifier: identifier, url: dst, options: nil)\n        } catch {\n            let _ = try? FileManager.default.removeItem(at: dst)\n            return nil\n        }\n    }\n\n    private func makeVideoAttachment(fromFilePath path: String, identifier: String) -> UNNotificationAttachment? {\n        let dst = self.attachmentsDirectoryURL().appendingPathComponent("\\(UUID().uuidString).mp4")\n        do {\n            try FileManager.default.copyItem(at: URL(fileURLWithPath: path), to: dst)\n            var options: [AnyHashable: Any]? = nil\n            if #available(iOS 14.0, *) {\n                options = [UNNotificationAttachmentOptionsTypeHintKey: UTType.mpeg4Movie.identifier]\n            }\n            return try UNNotificationAttachment(identifier: identifier, url: dst, options: options)\n        } catch {\n            let _ = try? FileManager.default.removeItem(at: dst)\n            return nil\n        }\n    }\n\n    private func storeCachedAvatar(_ data: Data, for peerId: PeerId) {\n        if self.avatarCache.count >= 250 {\n            self.avatarCache.removeAll(keepingCapacity: true)\n        }\n        self.avatarCache[peerId] = data\n    }\n\n    private func renderCircularAvatar(fromFilePath path: String) -> Data? {\n        guard let image = UIImage(contentsOfFile: path) else {\n            return nil\n        }\n        let size = CGSize(width: 128.0, height: 128.0)\n        let renderer = UIGraphicsImageRenderer(size: size)\n        let rendered = renderer.image { ctx in\n            let rect = CGRect(origin: .zero, size: size)\n            ctx.cgContext.addEllipse(in: rect)\n            ctx.cgContext.clip()\n            let scale = max(size.width / max(1.0, image.size.width), size.height / max(1.0, image.size.height))\n            let drawSize = CGSize(width: image.size.width * scale, height: image.size.height * scale)\n            let drawOrigin = CGPoint(x: (size.width - drawSize.width) * 0.5, y: (size.height - drawSize.height) * 0.5)\n            image.draw(in: CGRect(origin: drawOrigin, size: drawSize))\n        }\n        return rendered.pngData()\n    }\n\n    private func renderInitialsAvatar(letters: [String], peerId: PeerId) -> Data? {\n        let palette: [(UIColor, UIColor)] = [\n            (UIColor(red: 1.00, green: 0.53, blue: 0.37, alpha: 1.0), UIColor(red: 0.90, green: 0.32, blue: 0.31, alpha: 1.0)),\n            (UIColor(red: 1.00, green: 0.72, blue: 0.32, alpha: 1.0), UIColor(red: 0.95, green: 0.49, blue: 0.21, alpha: 1.0)),\n            (UIColor(red: 0.67, green: 0.53, blue: 0.98, alpha: 1.0), UIColor(red: 0.48, green: 0.37, blue: 0.91, alpha: 1.0)),\n            (UIColor(red: 0.46, green: 0.85, blue: 0.49, alpha: 1.0), UIColor(red: 0.25, green: 0.68, blue: 0.35, alpha: 1.0)),\n            (UIColor(red: 0.36, green: 0.82, blue: 0.89, alpha: 1.0), UIColor(red: 0.20, green: 0.63, blue: 0.82, alpha: 1.0)),\n            (UIColor(red: 0.38, green: 0.68, blue: 0.98, alpha: 1.0), UIColor(red: 0.22, green: 0.48, blue: 0.91, alpha: 1.0)),\n            (UIColor(red: 0.98, green: 0.51, blue: 0.70, alpha: 1.0), UIColor(red: 0.86, green: 0.31, blue: 0.54, alpha: 1.0))\n        ]\n        let idx = Int(abs(peerId.id._internalGetInt64Value()) % Int64(palette.count))\n        let colors = palette[idx]\n        let text = letters.prefix(2).joined().uppercased()\n\n        let size = CGSize(width: 128.0, height: 128.0)\n        let renderer = UIGraphicsImageRenderer(size: size)\n        let rendered = renderer.image { ctx in\n            let rect = CGRect(origin: .zero, size: size)\n            ctx.cgContext.addEllipse(in: rect)\n            ctx.cgContext.clip()\n            let cgColors = [colors.0.cgColor, colors.1.cgColor] as CFArray\n            if let gradient = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: cgColors, locations: [0.0, 1.0]) {\n                ctx.cgContext.drawLinearGradient(\n                    gradient,\n                    start: CGPoint(x: size.width * 0.5, y: 0.0),\n                    end: CGPoint(x: size.width * 0.5, y: size.height),\n                    options: []\n                )\n            }\n            if !text.isEmpty {\n                let attrs: [NSAttributedString.Key: Any] = [\n                    .font: UIFont.systemFont(ofSize: 52.0, weight: .semibold),\n                    .foregroundColor: UIColor.white\n                ]\n                let nsText = text as NSString\n                let textSize = nsText.size(withAttributes: attrs)\n                let drawRect = CGRect(\n                    x: (size.width - textSize.width) * 0.5,\n                    y: (size.height - textSize.height) * 0.5,\n                    width: textSize.width,\n                    height: textSize.height\n                )\n                nsText.draw(in: drawRect, withAttributes: attrs)\n            }\n        }\n        return rendered.pngData()\n    }\n}\n'
with open("submodules/TelegramUI/Sources/GGSideloadNotifications.swift", "w", encoding="utf-8") as f:
    f.write(gg_notif_swift)
print("Synced submodules/TelegramUI/Sources/GGSideloadNotifications.swift.")

gg_backup_swift = 'import Foundation\nimport SwiftSignalKit\nimport Postbox\nimport TelegramCore\nimport TelegramUIPreferences\nimport AccountContext\nimport GGCore\nimport GGSettingsUI\n\n/// Full Telegram + custom appearance assets backup/restore engine wired into `GGSettingsUIEnvironment`.\n/// Never exports session auth keys, passcodes, or wallet secrets.\nenum GGFullSettingsBackup {\n    private struct KeySpec {\n        let name: String\n        let key: ValueBoxKey\n        let category: String\n    }\n\n    private static let maxSingleAssetBytes = 12 * 1024 * 1024\n    private static let maxTotalAssetsBytes = 20 * 1024 * 1024\n\n    private static func sharedDataSpecs(includeProxies: Bool) -> [KeySpec] {\n        var specs: [KeySpec] = [\n            // Language\n            KeySpec(name: "localizationSettings", key: SharedDataKeys.localizationSettings, category: "language"),\n            // Theme & Appearance\n            KeySpec(name: "presentationThemeSettings", key: ApplicationSpecificSharedDataKeys.presentationThemeSettings, category: "appearance"),\n            KeySpec(name: "themeSettings", key: SharedDataKeys.themeSettings, category: "appearance"),\n            KeySpec(name: "wallapersState", key: SharedDataKeys.wallapersState, category: "appearance"),\n            KeySpec(name: "instantPagePresentationSettings", key: ApplicationSpecificSharedDataKeys.instantPagePresentationSettings, category: "appearance"),\n            // Notifications\n            KeySpec(name: "inAppNotificationSettings", key: ApplicationSpecificSharedDataKeys.inAppNotificationSettings, category: "notifications"),\n            // Media, Auto-Download & Cache\n            KeySpec(name: "automaticMediaDownloadSettings", key: ApplicationSpecificSharedDataKeys.automaticMediaDownloadSettings, category: "media"),\n            KeySpec(name: "autodownloadSettings", key: SharedDataKeys.autodownloadSettings, category: "media"),\n            KeySpec(name: "cacheStorageSettings", key: SharedDataKeys.cacheStorageSettings, category: "media"),\n            KeySpec(name: "mediaDisplaySettings", key: ApplicationSpecificSharedDataKeys.mediaDisplaySettings, category: "media"),\n            KeySpec(name: "mediaInputSettings", key: ApplicationSpecificSharedDataKeys.mediaInputSettings, category: "media"),\n            KeySpec(name: "musicPlaybackSettings", key: ApplicationSpecificSharedDataKeys.musicPlaybackSettings, category: "media"),\n            KeySpec(name: "generatedMediaStoreSettings", key: ApplicationSpecificSharedDataKeys.generatedMediaStoreSettings, category: "media"),\n            // Chats, Stickers, Translation, Browser, Calls & UI\n            KeySpec(name: "chatSettings", key: ApplicationSpecificSharedDataKeys.chatSettings, category: "chats"),\n            KeySpec(name: "stickerSettings", key: ApplicationSpecificSharedDataKeys.stickerSettings, category: "chats"),\n            KeySpec(name: "translationSettings", key: ApplicationSpecificSharedDataKeys.translationSettings, category: "chats"),\n            KeySpec(name: "webBrowserSettings", key: ApplicationSpecificSharedDataKeys.webBrowserSettings, category: "chats"),\n            KeySpec(name: "voiceCallSettings", key: ApplicationSpecificSharedDataKeys.voiceCallSettings, category: "chats"),\n            KeySpec(name: "callListSettings", key: ApplicationSpecificSharedDataKeys.callListSettings, category: "chats"),\n            KeySpec(name: "contactSynchronizationSettings", key: ApplicationSpecificSharedDataKeys.contactSynchronizationSettings, category: "chats"),\n            KeySpec(name: "experimentalUISettings", key: ApplicationSpecificSharedDataKeys.experimentalUISettings, category: "chats"),\n            KeySpec(name: "speechRecognitionSettings", key: ApplicationSpecificSharedDataKeys.speechRecognitionSettings, category: "chats"),\n            KeySpec(name: "newsFeedSettings", key: ApplicationSpecificSharedDataKeys.newsFeedSettings, category: "chats")\n        ]\n        if includeProxies {\n            specs.append(KeySpec(name: "proxySettings", key: SharedDataKeys.proxySettings, category: "proxy"))\n        }\n        return specs\n    }\n\n    private static let accountPreferenceSpecs: [KeySpec] = [\n        KeySpec(name: "globalNotifications", key: PreferencesKeys.globalNotifications, category: "notifications"),\n        KeySpec(name: "contactsSettings", key: PreferencesKeys.contactsSettings, category: "chats"),\n        KeySpec(name: "contentSettings", key: PreferencesKeys.contentSettings, category: "chats"),\n        KeySpec(name: "secretChatSettings", key: PreferencesKeys.secretChatSettings, category: "chats"),\n        KeySpec(name: "chatArchiveSettings", key: ApplicationSpecificPreferencesKeys.chatArchiveSettings, category: "chats"),\n        KeySpec(name: "chatListFilterSettings", key: ApplicationSpecificPreferencesKeys.chatListFilterSettings, category: "chats"),\n        KeySpec(name: "mediaAutoSaveSettings", key: ApplicationSpecificPreferencesKeys.mediaAutoSaveSettings, category: "media"),\n        KeySpec(name: "widgetSettings", key: ApplicationSpecificPreferencesKeys.widgetSettings, category: "chats")\n    ]\n\n    static func register() {\n        GGSettingsUIEnvironment.shared.exportTelegramBackup = { context, includeProxies, completion in\n            GGFullSettingsBackup.export(context: context, includeProxies: includeProxies, completion: completion)\n        }\n        GGSettingsUIEnvironment.shared.previewTelegramBackup = { backup in\n            return GGFullSettingsBackup.preview(backup: backup)\n        }\n        GGSettingsUIEnvironment.shared.applyTelegramBackup = { context, backup, completion in\n            GGFullSettingsBackup.apply(context: context, backup: backup, completion: completion)\n        }\n    }\n\n    private static func export(context: AccountContext, includeProxies: Bool, completion: @escaping ([String: Any]) -> Void) {\n        let sharedSpecs = GGFullSettingsBackup.sharedDataSpecs(includeProxies: includeProxies)\n        let prefSpecs = GGFullSettingsBackup.accountPreferenceSpecs\n\n        let sharedSignal = context.sharedContext.accountManager.transaction { transaction -> [String: String] in\n            var result: [String: String] = [:]\n            for spec in sharedSpecs {\n                if let entry = transaction.getSharedData(spec.key), !entry.data.isEmpty {\n                    result[spec.name] = entry.data.base64EncodedString()\n                }\n            }\n            return result\n        }\n\n        let accountPrefsSignal = context.account.postbox.transaction { transaction -> [String: String] in\n            var result: [String: String] = [:]\n            for spec in prefSpecs {\n                if let entry = transaction.getPreferencesEntry(key: spec.key), !entry.data.isEmpty {\n                    result[spec.name] = entry.data.base64EncodedString()\n                }\n            }\n            return result\n        }\n\n        let _ = (combineLatest(sharedSignal, accountPrefsSignal)\n        |> deliverOn(Queue.concurrentDefaultQueue())).start(next: { sharedDict, prefsDict in\n            let assets = GGFullSettingsBackup.exportCustomAssets()\n            var payload: [String: Any] = [\n                "version": 2,\n                "includeProxies": includeProxies,\n                "sharedData": sharedDict,\n                "accountPreferences": prefsDict\n            ]\n            if !assets.isEmpty {\n                payload["customAssets"] = assets\n            }\n            Queue.mainQueue().async {\n                completion(payload)\n            }\n        })\n    }\n\n    private static func preview(backup: [String: Any]) -> [GGTelegramBackupCategorySummary] {\n        let isRu = GGLocalization.shared.languageCode == "ru"\n        let sharedDict = backup["sharedData"] as? [String: String] ?? [:]\n        let prefsDict = backup["accountPreferences"] as? [String: String] ?? [:]\n        let assets = backup["customAssets"] as? [[String: String]] ?? []\n\n        var categoryCounts: [String: Int] = [:]\n        for spec in GGFullSettingsBackup.sharedDataSpecs(includeProxies: true) {\n            if let encoded = sharedDict[spec.name], !encoded.isEmpty {\n                categoryCounts[spec.category, default: 0] += 1\n            }\n        }\n        for spec in GGFullSettingsBackup.accountPreferenceSpecs {\n            if let encoded = prefsDict[spec.name], !encoded.isEmpty {\n                categoryCounts[spec.category, default: 0] += 1\n            }\n        }\n\n        let order: [(String, String, String)] = [\n            ("language", "Язык Telegram", "Telegram Language"),\n            ("appearance", "Тема и обои Telegram", "Themes & Wallpapers"),\n            ("notifications", "Уведомления Telegram", "Notifications"),\n            ("media", "Медиа, автозагрузка и кэш", "Media, Auto-Download & Cache"),\n            ("chats", "Чаты, стикеры, звонки и UI", "Chats, Stickers, Calls & UI"),\n            ("proxy", "Прокси (MTProto / SOCKS5)", "Proxy Settings")\n        ]\n\n        var summaries: [GGTelegramBackupCategorySummary] = []\n        for (cat, ruTitle, enTitle) in order {\n            if let count = categoryCounts[cat], count > 0 {\n                let title = isRu ? ruTitle : enTitle\n                let detail = isRu ? "Разделов: \\(count)" : "Entries: \\(count)"\n                summaries.append(GGTelegramBackupCategorySummary(title: title, detail: detail))\n            }\n        }\n\n        if !assets.isEmpty {\n            let title = isRu ? "Шрифты и фоны Ghostgram" : "Custom Fonts & Backgrounds"\n            let detail = isRu ? "Файлов: \\(assets.count)" : "Files: \\(assets.count)"\n            summaries.append(GGTelegramBackupCategorySummary(title: title, detail: detail))\n        }\n        return summaries\n    }\n\n    private static func apply(context: AccountContext, backup: [String: Any], completion: @escaping (Bool) -> Void) {\n        let sharedDict = backup["sharedData"] as? [String: String] ?? [:]\n        let prefsDict = backup["accountPreferences"] as? [String: String] ?? [:]\n        let assets = backup["customAssets"] as? [[String: String]] ?? []\n\n        let sharedSpecs = GGFullSettingsBackup.sharedDataSpecs(includeProxies: true)\n        let prefSpecs = GGFullSettingsBackup.accountPreferenceSpecs\n\n        var decodedShared: [(ValueBoxKey, Data)] = []\n        for spec in sharedSpecs {\n            if let encoded = sharedDict[spec.name], let data = Data(base64Encoded: encoded), !data.isEmpty {\n                decodedShared.append((spec.key, data))\n            }\n        }\n\n        var decodedPrefs: [(ValueBoxKey, Data)] = []\n        for spec in prefSpecs {\n            if let encoded = prefsDict[spec.name], let data = Data(base64Encoded: encoded), !data.isEmpty {\n                decodedPrefs.append((spec.key, data))\n            }\n        }\n\n        let sharedSignal: Signal<Void, NoError>\n        if decodedShared.isEmpty {\n            sharedSignal = .single(Void())\n        } else {\n            sharedSignal = context.sharedContext.accountManager.transaction { transaction -> Void in\n                for (key, data) in decodedShared {\n                    transaction.updateSharedData(key, { _ in\n                        return PreferencesEntry(data: data)\n                    })\n                }\n            }\n        }\n\n        let prefsSignal: Signal<Void, NoError>\n        if decodedPrefs.isEmpty {\n            prefsSignal = .single(Void())\n        } else {\n            prefsSignal = context.account.postbox.transaction { transaction -> Void in\n                for (key, data) in decodedPrefs {\n                    transaction.setPreferencesEntry(key: key, value: PreferencesEntry(data: data))\n                }\n            }\n        }\n\n        let _ = (combineLatest(sharedSignal, prefsSignal)\n        |> deliverOn(Queue.concurrentDefaultQueue())).start(next: { _, _ in\n            if !assets.isEmpty {\n                GGFullSettingsBackup.importCustomAssets(assets)\n            }\n            Queue.mainQueue().async {\n                completion(true)\n            }\n        })\n    }\n\n    private static func appearanceBaseDirectory() -> URL? {\n        guard let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first else {\n            return nil\n        }\n        return base.appendingPathComponent("ghostgram/appearance", isDirectory: true)\n    }\n\n    private static func exportCustomAssets() -> [[String: String]] {\n        guard let baseDir = GGFullSettingsBackup.appearanceBaseDirectory() else {\n            return []\n        }\n        let fm = FileManager.default\n        let candidateSubpaths: [(subdir: String, allowedExts: Set<String>)] = [\n            ("userFonts", ["ttf", "otf", "ttc", "woff", "woff2"]),\n            ("", ["mp4", "mov", "jpg", "jpeg", "png", "webp"])\n        ]\n\n        var results: [[String: String]] = []\n        var totalBytes = 0\n\n        for (subdir, allowedExts) in candidateSubpaths {\n            let dir = subdir.isEmpty ? baseDir : baseDir.appendingPathComponent(subdir, isDirectory: true)\n            guard let names = try? fm.contentsOfDirectory(atPath: dir.path) else {\n                continue\n            }\n            for name in names.sorted() {\n                if name.hasPrefix(".") || name.hasPrefix("import-") {\n                    continue\n                }\n                let url = dir.appendingPathComponent(name)\n                var isDir: ObjCBool = false\n                guard fm.fileExists(atPath: url.path, isDirectory: &isDir), !isDir.boolValue else {\n                    continue\n                }\n                let ext = url.pathExtension.lowercased()\n                guard allowedExts.contains(ext) else {\n                    continue\n                }\n                let size = (try? fm.attributesOfItem(atPath: url.path)[.size] as? NSNumber)?.intValue ?? 0\n                if size <= 0 || size > GGFullSettingsBackup.maxSingleAssetBytes {\n                    continue\n                }\n                if totalBytes + size > GGFullSettingsBackup.maxTotalAssetsBytes {\n                    continue\n                }\n                guard let data = try? Data(contentsOf: url) else {\n                    continue\n                }\n                totalBytes += data.count\n                let relPath = subdir.isEmpty ? name : "\\(subdir)/\\(name)"\n                results.append([\n                    "path": relPath,\n                    "data": data.base64EncodedString()\n                ])\n            }\n        }\n        return results\n    }\n\n    private static func importCustomAssets(_ assets: [[String: String]]) {\n        guard let baseDir = GGFullSettingsBackup.appearanceBaseDirectory() else {\n            return\n        }\n        let fm = FileManager.default\n        for item in assets {\n            guard let relPath = item["path"],\n                  let encoded = item["data"],\n                  !relPath.isEmpty,\n                  !relPath.contains(".."),\n                  !relPath.hasPrefix("/"),\n                  let data = Data(base64Encoded: encoded),\n                  data.count <= GGFullSettingsBackup.maxSingleAssetBytes else {\n                continue\n            }\n            let targetURL = baseDir.appendingPathComponent(relPath)\n            let parentDir = targetURL.deletingLastPathComponent()\n            try? fm.createDirectory(at: parentDir, withIntermediateDirectories: true)\n            try? data.write(to: targetURL, options: .atomic)\n        }\n    }\n}\n'
with open("submodules/TelegramUI/Sources/GGFullSettingsBackup.swift", "w", encoding="utf-8") as f:
    f.write(gg_backup_swift)
print("Synced submodules/TelegramUI/Sources/GGFullSettingsBackup.swift.")

for allowlist in (
    "submodules/Postbox/AllowedImporters.txt",
    "submodules/Postbox/AllowedPostboxAccess.txt",
):
    with open(allowlist, "r", encoding="utf-8") as f:
        lines = [l for l in f.read().splitlines() if l.strip()]
    changed = False
    for entry in (
        "submodules/TelegramUI/Sources/GGSideloadNotifications.swift",
        "submodules/TelegramUI/Sources/GGFullSettingsBackup.swift",
    ):
        if entry not in lines:
            lines.append(entry)
            changed = True
    if changed:
        lines = sorted(set(lines))
        with open(allowlist, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        print(f"Updated {allowlist}.")

# 4a) Core background-freeze primitives (GGCore, Network, Account, GGNickBadgeService, GGAntiDeleteCapture)
replace_once(
    "Ghostgram/GGCore/Sources/Core/GGCore.swift",
    """public enum GGCore {
    private static let lock = GGUnfairLock()
    private static var currentEnvironment: GGCoreEnvironment?

    /// The environment passed to `bootstrap`, or nil before it.""",
    """public enum GGCore {
    private static let lock = GGUnfairLock()
    private static var currentEnvironment: GGCoreEnvironment?
    private static var appInBackground: Bool = false

    /// Thread-safe background state updated by `SharedWakeupManager` so non-UI modules
    /// (such as `GGFeaturesShared`) can skip heavy background work without importing UIKit.
    public static var isAppInBackground: Bool {
        get {
            return GGCore.lock.withLock {
                return GGCore.appInBackground
            }
        }
        set {
            GGCore.lock.withLock {
                GGCore.appInBackground = newValue
            }
        }
    }

    /// The environment passed to `bootstrap`, or nil before it.""",
    "add GGCore.isAppInBackground",
)

replace_once(
    "submodules/TelegramCore/Sources/Network/Network.swift",
    """    public let shouldKeepConnection = Promise<Bool>(false)
    private let shouldKeepConnectionDisposable = MetaDisposable()""",
    """    public let shouldKeepConnection = Promise<Bool>(false)
    public let isApplicationInForeground = Promise<Bool>(true)
    private let shouldKeepConnectionDisposable = MetaDisposable()""",
    "add Network.isApplicationInForeground",
)
replace_once(
    "submodules/TelegramCore/Sources/Network/Network.swift",
    """    private func makeWorker(datacenterId: Int, isCdn: Bool, isMedia: Bool, tag: MediaResourceFetchTag?, continueInBackground: Bool = false) -> Download {
        let queue = Queue.mainQueue()
        let shouldKeepWorkerConnection: Signal<Bool, NoError> = combineLatest(queue: queue, self.shouldKeepConnection.get(), self.shouldExplicitelyKeepWorkerConnections.get(), self.shouldKeepBackgroundDownloadConnections.get())
        |> map { shouldKeepConnection, shouldExplicitelyKeepWorkerConnections, shouldKeepBackgroundDownloadConnections -> Bool in
            return shouldKeepConnection || shouldExplicitelyKeepWorkerConnections || (continueInBackground && shouldKeepBackgroundDownloadConnections)
        }
        |> distinctUntilChanged""",
    """    private func makeWorker(datacenterId: Int, isCdn: Bool, isMedia: Bool, tag: MediaResourceFetchTag?, continueInBackground: Bool = false) -> Download {
        let queue = Queue.mainQueue()
        let shouldKeepWorkerConnection: Signal<Bool, NoError> = combineLatest(queue: queue, self.shouldKeepConnection.get(), self.isApplicationInForeground.get(), self.shouldExplicitelyKeepWorkerConnections.get(), self.shouldKeepBackgroundDownloadConnections.get())
        |> map { shouldKeepConnection, isApplicationInForeground, shouldExplicitelyKeepWorkerConnections, shouldKeepBackgroundDownloadConnections -> Bool in
            return (shouldKeepConnection && isApplicationInForeground) || shouldExplicitelyKeepWorkerConnections || (continueInBackground && shouldKeepBackgroundDownloadConnections)
        }
        |> distinctUntilChanged""",
    "pause idle media workers in background",
)

replace_once(
    "submodules/TelegramCore/Sources/Account/Account.swift",
    """        self.network.shouldKeepConnection.set(shouldBeMaster)
        self.network.shouldExplicitelyKeepWorkerConnections.set(self.shouldExplicitelyKeepWorkerConnections.get())
        self.network.shouldKeepBackgroundDownloadConnections.set(self.shouldKeepBackgroundDownloadConnections.get())
        
        self.managedServiceViewsDisposable.set(shouldBeMaster.start(next: { [weak self] value in""",
    """        self.network.shouldKeepConnection.set(shouldBeMaster)
        let ggSideloadBackgroundFreeze = getenv("GG_SIDELOAD_FALLBACK") != nil
        self.network.isApplicationInForeground.set(
            ggSideloadBackgroundFreeze ? self.applicationInForeground.get() : .single(true)
        )
        self.network.shouldExplicitelyKeepWorkerConnections.set(self.shouldExplicitelyKeepWorkerConnections.get())
        self.network.shouldKeepBackgroundDownloadConnections.set(self.shouldKeepBackgroundDownloadConnections.get())
        
        let shouldRunServiceViews: Signal<Bool, NoError>
        if ggSideloadBackgroundFreeze {
            shouldRunServiceViews = combineLatest(shouldBeMaster, self.applicationInForeground.get())
            |> map { master, inForeground in
                return master && inForeground
            }
            |> distinctUntilChanged
        } else {
            shouldRunServiceViews = shouldBeMaster
        }
        
        self.managedServiceViewsDisposable.set(shouldRunServiceViews.start(next: { [weak self] value in""",
    "freeze managedServiceViews and media workers in sideload background",
)

replace_once(
    "Ghostgram/Features/ProfileExport/Sources/NickBadge/GGNickBadgeService.swift",
    '    static let isEnabled = GGSetting<Bool>("nickBadge.isEnabled", default: true)',
    '    static let isEnabled = GGSetting<Bool>("nickBadge.isEnabled", default: false)',
    "disable GCONNECT badges by default",
)

replace_once(
    "Ghostgram/Features/Shared/Sources/AntiDelete/Capture/GGAntiDeleteCapture.swift",
    "    static func messagesWillBeDeleted(_ request: GGDeletionRequest) -> Set<MessageId> {",
    """    private static func isPeerMutedInTransaction(_ transaction: Transaction, peer: Peer) -> Bool {
        let globalSettings = (transaction.getPreferencesEntry(key: PreferencesKeys.globalNotifications)?.get(GlobalNotificationSettings.self) ?? GlobalNotificationSettings.defaultSettings).effective
        let defaultEnabled: Bool
        if let channel = peer as? TelegramChannel {
            if case .broadcast = channel.info {
                defaultEnabled = globalSettings.channels.enabled
            } else {
                defaultEnabled = globalSettings.groupChats.enabled
            }
        } else if peer is TelegramGroup {
            defaultEnabled = globalSettings.groupChats.enabled
        } else {
            defaultEnabled = globalSettings.privateChats.enabled
        }
        let nowTimestamp = Int32(Date().timeIntervalSince1970)
        if let peerSettings = transaction.getPeerNotificationSettings(id: peer.id) as? TelegramPeerNotificationSettings {
            switch peerSettings.muteState {
            case .unmuted:
                return false
            case let .muted(until):
                return until > nowTimestamp
            case .default:
                return !defaultEnabled
            }
        }
        return !defaultEnabled
    }

    private static func shouldSkipMutedChannelInBackground(transaction: Transaction, chatPeer: Peer?, message: Message) -> Bool {
        guard GGCore.isAppInBackground, let chatPeer else {
            return false
        }
        guard chatPeer is TelegramChannel || chatPeer is TelegramGroup else {
            return false
        }
        if !message.flags.contains(.Incoming) {
            return false
        }
        if message.personal || message.attributes.contains(where: { $0 is ConsumablePersonalMentionMessageAttribute }) {
            return false
        }
        return GGAntiDeleteCapture.isPeerMutedInTransaction(transaction, peer: chatPeer)
    }

    static func messagesWillBeDeleted(_ request: GGDeletionRequest) -> Set<MessageId> {""",
    "add background muted-channel AntiDelete guard helper",
)
replace_once(
    "Ghostgram/Features/Shared/Sources/AntiDelete/Capture/GGAntiDeleteCapture.swift",
    """            if !policy.keepsDeleted(message, source: request.source, chatPeer: chatPeer) {
                continue
            }""",
    """            if GGAntiDeleteCapture.shouldSkipMutedChannelInBackground(transaction: transaction, chatPeer: chatPeer, message: message) {
                continue
            }
            if !policy.keepsDeleted(message, source: request.source, chatPeer: chatPeer) {
                continue
            }""",
    "skip background muted-channel deletion capture",
)
replace_once(
    "Ghostgram/Features/Shared/Sources/AntiDelete/Capture/GGAntiDeleteCapture.swift",
    """        let chatPeer = request.transaction.getPeer(previous.id.peerId)
        if !policy.keepsEdits(chatPeerId: previous.id.peerId, chatPeer: chatPeer) {
            return result
        }""",
    """        let chatPeer = request.transaction.getPeer(previous.id.peerId)
        if GGAntiDeleteCapture.shouldSkipMutedChannelInBackground(transaction: request.transaction, chatPeer: chatPeer, message: previous) {
            return result
        }
        if !policy.keepsEdits(chatPeerId: previous.id.peerId, chatPeer: chatPeer) {
            return result
        }""",
    "skip background muted-channel edit capture",
)

# 4b) AppDelegate.swift: wire GGSideloadBackgroundNotifier + wakeupManager + guard APNs + disable 0.5s memory polling timer in release
app_del_path = "submodules/TelegramUI/Sources/AppDelegate.swift"
replace_once(
    app_del_path,
    "    private var pushRegistry: PKPushRegistry?",
    "    private var pushRegistry: PKPushRegistry?\n    private var sideloadNotifier: GGSideloadBackgroundNotifier?",
    "add sideloadNotifier property",
)
replace_once(
    app_del_path,
    r"""            let wakeupManager = SharedWakeupManager(beginBackgroundTask: { name, expiration in
                let id = application.beginBackgroundTask(withName: name, expirationHandler: expiration)
                Logger.shared.log("App \(self.episodeId)", "Begin background task \(name): \(id)")
                print("App \(self.episodeId)", "Begin background task \(name): \(id)")
                return id
            }, endBackgroundTask: { id in
                print("App \(self.episodeId)", "End background task \(id)")
                Logger.shared.log("App \(self.episodeId)", "End background task \(id)")
                application.endBackgroundTask(id)
            }, backgroundTimeRemaining: { application.backgroundTimeRemaining }, acquireIdleExtension: {
                return applicationBindings.pushIdleTimerExtension()
            }, activeAccounts: earlyValuesUntilPublished(early: launchPrimaryWakeupAccounts, published: publishedWakeupAccounts), liveLocationPolling: liveLocationPolling, watchTasks: .single(nil), inForeground: applicationBindings.applicationInForeground, hasActiveAudioSession: self.hasActiveAudioSession.get(), notificationManager: notificationManager, mediaManager: sharedContext.mediaManager, callManager: sharedContext.callManager, accountUserInterfaceInUse: { id in
                return sharedContext.accountUserInterfaceInUse(id)
            }, presentationData: {
                return sharedContext.currentPresentationData.with({ $0 })
            })""",
    r"""            let allAccountsNotifications = accountManager.sharedData(keys: [ApplicationSpecificSharedDataKeys.inAppNotificationSettings])
            |> map { sharedData -> Bool in
                let settings = sharedData.entries[ApplicationSpecificSharedDataKeys.inAppNotificationSettings]?.get(InAppNotificationSettings.self) ?? InAppNotificationSettings.defaultSettings
                return settings.displayNotificationsFromAllAccounts
            }
            |> distinctUntilChanged
            let wakeupManager = SharedWakeupManager(beginBackgroundTask: { name, expiration in
                let id = application.beginBackgroundTask(withName: name, expirationHandler: expiration)
                Logger.shared.log("App \(self.episodeId)", "Begin background task \(name): \(id)")
                print("App \(self.episodeId)", "Begin background task \(name): \(id)")
                return id
            }, endBackgroundTask: { id in
                print("App \(self.episodeId)", "End background task \(id)")
                Logger.shared.log("App \(self.episodeId)", "End background task \(id)")
                application.endBackgroundTask(id)
            }, backgroundTimeRemaining: { application.backgroundTimeRemaining }, acquireIdleExtension: {
                return applicationBindings.pushIdleTimerExtension()
            }, activeAccounts: earlyValuesUntilPublished(early: launchPrimaryWakeupAccounts, published: publishedWakeupAccounts), liveLocationPolling: liveLocationPolling, watchTasks: .single(nil), inForeground: applicationBindings.applicationInForeground, hasActiveAudioSession: self.hasActiveAudioSession.get(), notificationManager: notificationManager, mediaManager: sharedContext.mediaManager, callManager: sharedContext.callManager, accountUserInterfaceInUse: { id in
                return sharedContext.accountUserInterfaceInUse(id)
            }, presentationData: {
                return sharedContext.currentPresentationData.with({ $0 })
            }, allAccountsNotifications: allAccountsNotifications)
            self.sideloadNotifier = GGSideloadBackgroundNotifier(sharedContext: sharedContext, appLockContext: appLockContext, wakeupManager: wakeupManager)""",
    "wire wakeupManager and sideloadNotifier",
)
replace_once(
    app_del_path,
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
    app_del_path,
    r"""        var previousReportedMemoryConsumption = 0
        let _ = Foundation.Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true, block: { _ in
            let value = getMemoryConsumption()
            if abs(value - previousReportedMemoryConsumption) > 1 * 1024 * 1024 {
                previousReportedMemoryConsumption = value
                Logger.shared.log("App \(self.episodeId)", "Memory consumption: \(value / (1024 * 1024)) MB")
                
                if self.contextValue?.context.sharedContext.immediateExperimentalUISettings.crashOnMemoryPressure == true {
                    let memoryUsageOverlayView: UILabel
                    if let current = self.memoryUsageOverlayView {
                        memoryUsageOverlayView = current
                    } else {
                        memoryUsageOverlayView = UILabel()
                        if #available(iOS 13.0, *) {
                            memoryUsageOverlayView.textColor = .label
                        } else {
                            memoryUsageOverlayView.textColor = .black
                        }
                        memoryUsageOverlayView.font = Font.regular(11.0)
                        memoryUsageOverlayView.layer.zPosition = 1000.0
                        self.memoryUsageOverlayView = memoryUsageOverlayView
                        self.window?.addSubview(memoryUsageOverlayView)
                        
                        memoryUsageOverlayView.center = CGPoint(x: 5.0, y: 36.0)
                    }
                    
                    memoryUsageOverlayView.text = "\(value / (1024 * 1024)) MB"
                    memoryUsageOverlayView.sizeToFit()
                } else {
                    if let memoryUsageOverlayView = self.memoryUsageOverlayView {
                        self.memoryUsageOverlayView = nil
                        memoryUsageOverlayView.removeFromSuperview()
                    }
                }
                
                if !buildConfig.isAppStoreBuild {
                    if value >= 2000 * 1024 * 1024 {
                        if self.contextValue?.context.sharedContext.immediateExperimentalUISettings.crashOnMemoryPressure == true {
                        }
                    }
                }
            }
        })""",
    r"""        if isDebugConfiguration || buildConfig.isInternalBuild {
            var previousReportedMemoryConsumption = 0
            let _ = Foundation.Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true, block: { _ in
                let value = getMemoryConsumption()
                if abs(value - previousReportedMemoryConsumption) > 1 * 1024 * 1024 {
                    previousReportedMemoryConsumption = value
                    Logger.shared.log("App \(self.episodeId)", "Memory consumption: \(value / (1024 * 1024)) MB")
                    
                    if self.contextValue?.context.sharedContext.immediateExperimentalUISettings.crashOnMemoryPressure == true {
                        let memoryUsageOverlayView: UILabel
                        if let current = self.memoryUsageOverlayView {
                            memoryUsageOverlayView = current
                        } else {
                            memoryUsageOverlayView = UILabel()
                            if #available(iOS 13.0, *) {
                                memoryUsageOverlayView.textColor = .label
                            } else {
                                memoryUsageOverlayView.textColor = .black
                            }
                            memoryUsageOverlayView.font = Font.regular(11.0)
                            memoryUsageOverlayView.layer.zPosition = 1000.0
                            self.memoryUsageOverlayView = memoryUsageOverlayView
                            self.window?.addSubview(memoryUsageOverlayView)
                            
                            memoryUsageOverlayView.center = CGPoint(x: 5.0, y: 36.0)
                        }
                        
                        memoryUsageOverlayView.text = "\(value / (1024 * 1024)) MB"
                        memoryUsageOverlayView.sizeToFit()
                    } else {
                        if let memoryUsageOverlayView = self.memoryUsageOverlayView {
                            self.memoryUsageOverlayView = nil
                            memoryUsageOverlayView.removeFromSuperview()
                        }
                    }
                    
                    if !buildConfig.isAppStoreBuild {
                        if value >= 2000 * 1024 * 1024 {
                            if self.contextValue?.context.sharedContext.immediateExperimentalUISettings.crashOnMemoryPressure == true {
                            }
                        }
                    }
                }
            })
        }""",
    "disable 0.5s memory polling timer in release builds",
)
replace_once(
    app_del_path,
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
    app_del_path,
    r"""                                Logger.shared.log("App \(self.episodeId)", "register for notifications: invoke registerForRemoteNotifications")
                                UIApplication.shared.registerForRemoteNotifications()""",
    r"""                                if getenv("GG_SIDELOAD_FALLBACK") != nil {
                                    UIApplication.shared.unregisterForRemoteNotifications()
                                } else {
                                    Logger.shared.log("App \(self.episodeId)", "register for notifications: invoke registerForRemoteNotifications")
                                    UIApplication.shared.registerForRemoteNotifications()
                                }""",
    "sideload push registration (authorized)",
)

# 4c) SharedWakeupManager.swift: eco-pulse keep-alive (90s sleep / 6s pulse on LPM or <10%) + on-demand worker leases
wakeup_path = "submodules/TelegramUI/Sources/SharedWakeupManager.swift"
replace_once(
    wakeup_path,
    "import TelegramAudio\nimport TelegramPresentationData",
    "import TelegramAudio\nimport TelegramPresentationData\nimport GGCore",
    "import GGCore in SharedWakeupManager",
)
replace_once(
    wakeup_path,
    "    private var silenceAudioRenderer: MediaPlayerAudioRenderer?",
    """    private final class GGKeepAliveObserverBridge: NSObject {
        weak var owner: SharedWakeupManager?
        init(owner: SharedWakeupManager) {
            self.owner = owner
        }
        @objc func handleAudioInterruption(_ notification: Notification) {
            guard let userInfo = notification.userInfo,
                  let raw = userInfo[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: raw) else {
                return
            }
            if type == .ended {
                Queue.mainQueue().after(0.4) { [weak self] in
                    self?.owner?.ggUpdateSideloadKeepAlive()
                }
            }
        }
        @objc func handleMediaServicesReset(_ notification: Notification) {
            Queue.mainQueue().after(0.4) { [weak self] in
                self?.owner?.ggResetAndRestartSideloadKeepAlive()
            }
        }
        @objc func handlePowerStateChange(_ notification: Notification) {
            Queue.mainQueue().async { [weak self] in
                self?.owner?.checkTasks()
            }
        }
        @objc func handleBatteryLevelChange(_ notification: Notification) {
            Queue.mainQueue().async { [weak self] in
                self?.owner?.checkTasks()
            }
        }
    }

    private var silenceAudioRenderer: MediaPlayerAudioRenderer?
    private var ggSilentKeepAlivePlayer: AVAudioPlayer?
    private var ggKeepAliveBridge: GGKeepAliveObserverBridge?
    private var ggAllAccountsNotifications: Bool = true
    private var ggAllAccountsNotificationsDisposable: Disposable?
    private var ggNotificationFetchLeaseCounts: [AccountRecordId: Int] = [:]
    private var ggEcoPulseWindowOpen: Bool = false
    private var ggEcoPulseSleeping: Bool = false
    private var ggEcoPulseWindowStartedAt: CFAbsoluteTime = 0
    private var ggEcoPulseTimer: DispatchSourceTimer?""",
    "add keep-alive and eco-pulse properties",
)
replace_once(
    wakeup_path,
    "    public init(beginBackgroundTask: @escaping (String, @escaping () -> Void) -> UIBackgroundTaskIdentifier?, endBackgroundTask: @escaping (UIBackgroundTaskIdentifier) -> Void, backgroundTimeRemaining: @escaping () -> Double, acquireIdleExtension: @escaping () -> Disposable?, activeAccounts: Signal<(primary: Account?, accounts: [(AccountRecordId, Account)]), NoError>, liveLocationPolling: Signal<AccountRecordId?, NoError>, watchTasks: Signal<AccountRecordId?, NoError>, inForeground: Signal<Bool, NoError>, hasActiveAudioSession: Signal<Bool, NoError>, notificationManager: SharedNotificationManager?, mediaManager: MediaManager, callManager: PresentationCallManager?, accountUserInterfaceInUse: @escaping (AccountRecordId) -> Signal<Bool, NoError>, presentationData: @escaping () -> PresentationData?) {",
    "    public init(beginBackgroundTask: @escaping (String, @escaping () -> Void) -> UIBackgroundTaskIdentifier?, endBackgroundTask: @escaping (UIBackgroundTaskIdentifier) -> Void, backgroundTimeRemaining: @escaping () -> Double, acquireIdleExtension: @escaping () -> Disposable?, activeAccounts: Signal<(primary: Account?, accounts: [(AccountRecordId, Account)]), NoError>, liveLocationPolling: Signal<AccountRecordId?, NoError>, watchTasks: Signal<AccountRecordId?, NoError>, inForeground: Signal<Bool, NoError>, hasActiveAudioSession: Signal<Bool, NoError>, notificationManager: SharedNotificationManager?, mediaManager: MediaManager, callManager: PresentationCallManager?, accountUserInterfaceInUse: @escaping (AccountRecordId) -> Signal<Bool, NoError>, presentationData: @escaping () -> PresentationData?, allAccountsNotifications: Signal<Bool, NoError> = .single(true)) {",
    "add allAccountsNotifications parameter to SharedWakeupManager.init",
)
replace_once(
    wakeup_path,
    """            strongSelf.inForeground = value
            if value {
                strongSelf.activeExplicitExtensionTimer?.invalidate()""",
    """            strongSelf.inForeground = value
            GGCore.isAppInBackground = !value
            if value {
                strongSelf.ggCancelEcoPulse()
                strongSelf.activeExplicitExtensionTimer?.invalidate()""",
    "sync GGCore.isAppInBackground and cancel eco-pulse on foreground",
)
replace_once(
    wakeup_path,
    """        self.hasActiveAudioSessionDisposable = (hasActiveAudioSession
        |> deliverOnMainQueue).startStrict(next: { [weak self] value in
            guard let strongSelf = self else {
                return
            }
            strongSelf.hasActiveAudioSession = value
            strongSelf.checkTasks()
        })""",
    """        self.hasActiveAudioSessionDisposable = (hasActiveAudioSession
        |> deliverOnMainQueue).startStrict(next: { [weak self] value in
            guard let strongSelf = self else {
                return
            }
            strongSelf.hasActiveAudioSession = value
            strongSelf.checkTasks()
        })

        self.ggAllAccountsNotificationsDisposable = (allAccountsNotifications
        |> distinctUntilChanged
        |> deliverOnMainQueue).startStrict(next: { [weak self] value in
            guard let self else {
                return
            }
            self.ggAllAccountsNotifications = value
            self.checkTasks()
        })""",
    "subscribe allAccountsNotifications in SharedWakeupManager",
)
replace_once(
    wakeup_path,
    """        self.keepIdleDisposable?.dispose()""",
    """        self.keepIdleDisposable?.dispose()
        if let bridge = self.ggKeepAliveBridge {
            NotificationCenter.default.removeObserver(bridge)
            self.ggKeepAliveBridge = nil
        }
        self.ggSilentKeepAlivePlayer?.stop()
        self.ggSilentKeepAlivePlayer = nil
        self.ggAllAccountsNotificationsDisposable?.dispose()
        self.ggEcoPulseTimer?.cancel()
        self.ggEcoPulseTimer = nil""",
    "cleanup keep-alive and eco-pulse resources in deinit",
)
replace_once(
    wakeup_path,
    "        self.updateAccounts(hasTasks: hasTasksForBackgroundExtension, endTaskAfterTransactionsComplete: endTaskAfterTransactionsComplete)",
    "        self.ggUpdateSideloadKeepAlive()\n        self.updateAccounts(hasTasks: hasTasksForBackgroundExtension, endTaskAfterTransactionsComplete: endTaskAfterTransactionsComplete)",
    "call ggUpdateSideloadKeepAlive",
)
replace_once(
    wakeup_path,
    """        if self.inForeground || self.hasActiveAudioSession || self.isInBackgroundExtension || self.backgroundProcessingTaskId != nil || self.backgroundStoryProcessingTaskId != nil || hasBackgroundLocationTask || (hasTasks && self.currentExternalCompletion != nil) || self.activeExplicitExtensionTimer != nil || self.silenceAudioRenderer != nil {
            Logger.shared.log("Wakeup", "enableBeginTransactions: true (active)")
            
            for (account, primary, tasks) in self.accountsAndTasks {
                account.postbox.setCanBeginTransactions(true)
                
                if (self.inForeground && primary) || !tasks.isEmpty || (self.activeExplicitExtensionTimer != nil && primary) {
                    account.shouldBeServiceTaskMaster.set(.single(.always))
                } else {
                    account.shouldBeServiceTaskMaster.set(.single(.never))
                }
                account.shouldExplicitelyKeepWorkerConnections.set(.single(tasks.backgroundAudio || tasks.backgroundLocation || tasks.importantTasks.pendingStoryCount != 0 || tasks.importantTasks.pendingMessageCount != 0))""",
    """        let ggSideloadSocketActive = !self.inForeground && self.ggShouldKeepBackgroundSocketOpen()
        if self.inForeground || self.hasActiveAudioSession || self.isInBackgroundExtension || self.backgroundProcessingTaskId != nil || self.backgroundStoryProcessingTaskId != nil || hasBackgroundLocationTask || (hasTasks && self.currentExternalCompletion != nil) || self.activeExplicitExtensionTimer != nil || self.silenceAudioRenderer != nil || ggSideloadSocketActive {
            Logger.shared.log("Wakeup", "enableBeginTransactions: true (active)")
            
            for (account, primary, tasks) in self.accountsAndTasks {
                account.postbox.setCanBeginTransactions(true)
                
                let ggNeedsMediaWorkers = self.ggNotificationFetchLeaseCounts[account.id, default: 0] > 0
                let ggAccountWantsBackgroundSocket = ggSideloadSocketActive && (primary || self.ggAllAccountsNotifications || ggNeedsMediaWorkers)
                if (self.inForeground && primary) || !tasks.isEmpty || (self.activeExplicitExtensionTimer != nil && primary) || ggAccountWantsBackgroundSocket {
                    account.shouldBeServiceTaskMaster.set(.single(.always))
                } else {
                    account.shouldBeServiceTaskMaster.set(.single(.never))
                }
                account.shouldExplicitelyKeepWorkerConnections.set(.single(tasks.backgroundAudio || tasks.backgroundLocation || tasks.importantTasks.pendingStoryCount != 0 || tasks.importantTasks.pendingMessageCount != 0 || ggNeedsMediaWorkers))""",
    "gate background sockets and worker leases in updateAccounts",
)

keep_alive_helper = r"""    func ggBeginNotificationFetchLease(accountId: AccountRecordId) -> Disposable {
        let released = Atomic<Bool>(value: false)
        Queue.mainQueue().async { [weak self] in
            guard let self, !released.with({ $0 }) else {
                return
            }
            self.ggNotificationFetchLeaseCounts[accountId, default: 0] += 1
            self.checkTasks()
        }
        return ActionDisposable { [weak self] in
            let wasReleased = released.swap(true)
            guard !wasReleased else {
                return
            }
            Queue.mainQueue().async {
                guard let self else {
                    return
                }
                let current = self.ggNotificationFetchLeaseCounts[accountId, default: 0]
                if current <= 1 {
                    self.ggNotificationFetchLeaseCounts.removeValue(forKey: accountId)
                } else {
                    self.ggNotificationFetchLeaseCounts[accountId] = current - 1
                }
                self.checkTasks()
            }
        }
    }

    private func ggShouldKeepSideloadAlive() -> Bool {
        return getenv("GG_SIDELOAD_FALLBACK") != nil
    }

    private func ggIsEcoPulseMode() -> Bool {
        guard getenv("GG_SIDELOAD_FALLBACK") != nil else {
            return false
        }
        if ProcessInfo.processInfo.isLowPowerModeEnabled {
            return true
        }
        let state = UIDevice.current.batteryState
        if state != .charging && state != .full {
            let level = UIDevice.current.batteryLevel
            if level >= 0.0 && level < 0.10 {
                return true
            }
        }
        return false
    }

    private func ggShouldKeepBackgroundSocketOpen() -> Bool {
        guard getenv("GG_SIDELOAD_FALLBACK") != nil else {
            return false
        }
        if self.ggIsEcoPulseMode() {
            return self.ggEcoPulseWindowOpen || !self.ggNotificationFetchLeaseCounts.isEmpty
        }
        return true
    }

    private func ggCancelEcoPulse() {
        self.ggEcoPulseTimer?.cancel()
        self.ggEcoPulseTimer = nil
        self.ggEcoPulseWindowOpen = false
        self.ggEcoPulseSleeping = false
        self.ggEcoPulseWindowStartedAt = 0
    }

    private func ggScheduleEcoPulseTimer(after seconds: Int, leewaySeconds: Int, handler: @escaping () -> Void) {
        self.ggEcoPulseTimer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: DispatchQueue.main)
        timer.schedule(deadline: .now() + .seconds(seconds), leeway: .seconds(leewaySeconds))
        timer.setEventHandler(handler: handler)
        self.ggEcoPulseTimer = timer
        timer.resume()
    }

    private func ggEnterEcoPulseSleep() {
        self.ggEcoPulseWindowOpen = false
        self.ggEcoPulseSleeping = true
        self.ggEcoPulseWindowStartedAt = 0
        self.ggScheduleEcoPulseTimer(after: 90, leewaySeconds: 25) { [weak self] in
            guard let self else {
                return
            }
            guard !self.inForeground && self.ggIsEcoPulseMode() else {
                self.ggCancelEcoPulse()
                self.checkTasks()
                return
            }
            self.ggEcoPulseSleeping = false
            self.ggEcoPulseWindowOpen = true
            self.ggEcoPulseWindowStartedAt = CFAbsoluteTimeGetCurrent()
            self.checkTasks()
            self.ggScheduleEcoPulseWakeEnd(delaySeconds: 6)
        }
    }

    private func ggScheduleEcoPulseWakeEnd(delaySeconds: Int) {
        self.ggScheduleEcoPulseTimer(after: delaySeconds, leewaySeconds: 1) { [weak self] in
            guard let self else {
                return
            }
            guard !self.inForeground && self.ggIsEcoPulseMode() else {
                self.ggCancelEcoPulse()
                self.checkTasks()
                return
            }
            let elapsed = CFAbsoluteTimeGetCurrent() - self.ggEcoPulseWindowStartedAt
            if !self.ggNotificationFetchLeaseCounts.isEmpty && elapsed < 14.0 {
                self.ggScheduleEcoPulseWakeEnd(delaySeconds: 2)
                return
            }
            self.ggEnterEcoPulseSleep()
            self.checkTasks()
        }
    }

    private func ggUpdateEcoPulseState() {
        guard !self.inForeground && self.ggIsEcoPulseMode() else {
            if self.ggEcoPulseTimer != nil || self.ggEcoPulseWindowOpen || self.ggEcoPulseSleeping {
                self.ggCancelEcoPulse()
            }
            return
        }
        if !self.ggEcoPulseWindowOpen && !self.ggEcoPulseSleeping {
            self.ggEnterEcoPulseSleep()
        }
    }

    private func ggEnsureKeepAliveObservers() {
        guard self.ggKeepAliveBridge == nil else {
            return
        }
        if !UIDevice.current.isBatteryMonitoringEnabled {
            UIDevice.current.isBatteryMonitoringEnabled = true
        }
        let bridge = GGKeepAliveObserverBridge(owner: self)
        self.ggKeepAliveBridge = bridge
        NotificationCenter.default.addObserver(
            bridge,
            selector: #selector(GGKeepAliveObserverBridge.handleAudioInterruption(_:)),
            name: AVAudioSession.interruptionNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            bridge,
            selector: #selector(GGKeepAliveObserverBridge.handleMediaServicesReset(_:)),
            name: AVAudioSession.mediaServicesWereResetNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            bridge,
            selector: #selector(GGKeepAliveObserverBridge.handlePowerStateChange(_:)),
            name: NSNotification.Name.NSProcessInfoPowerStateDidChange,
            object: nil
        )
        NotificationCenter.default.addObserver(
            bridge,
            selector: #selector(GGKeepAliveObserverBridge.handleBatteryLevelChange(_:)),
            name: UIDevice.batteryLevelDidChangeNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            bridge,
            selector: #selector(GGKeepAliveObserverBridge.handleBatteryLevelChange(_:)),
            name: UIDevice.batteryStateDidChangeNotification,
            object: nil
        )
    }

    private func ggBuildSilentWavData(durationSeconds: Int) -> Data {
        let sampleRate: UInt32 = 8000
        let channels: UInt16 = 1
        let bitsPerSample: UInt16 = 16
        let byteRate: UInt32 = sampleRate * UInt32(channels) * UInt32(bitsPerSample / 8)
        let blockAlign: UInt16 = channels * (bitsPerSample / 8)
        let dataSize: UInt32 = byteRate * UInt32(max(1, durationSeconds))
        let chunkSize: UInt32 = 36 + dataSize

        var wav = Data(capacity: 44 + Int(dataSize))
        wav.append(contentsOf: [0x52, 0x49, 0x46, 0x46]) // RIFF
        withUnsafeBytes(of: chunkSize.littleEndian) { wav.append(contentsOf: $0) }
        wav.append(contentsOf: [0x57, 0x41, 0x56, 0x45]) // WAVE
        wav.append(contentsOf: [0x66, 0x6d, 0x74, 0x20]) // fmt 
        withUnsafeBytes(of: UInt32(16).littleEndian) { wav.append(contentsOf: $0) }
        withUnsafeBytes(of: UInt16(1).littleEndian) { wav.append(contentsOf: $0) }
        withUnsafeBytes(of: channels.littleEndian) { wav.append(contentsOf: $0) }
        withUnsafeBytes(of: sampleRate.littleEndian) { wav.append(contentsOf: $0) }
        withUnsafeBytes(of: byteRate.littleEndian) { wav.append(contentsOf: $0) }
        withUnsafeBytes(of: blockAlign.littleEndian) { wav.append(contentsOf: $0) }
        withUnsafeBytes(of: bitsPerSample.littleEndian) { wav.append(contentsOf: $0) }
        wav.append(contentsOf: [0x64, 0x61, 0x74, 0x61]) // data
        withUnsafeBytes(of: dataSize.littleEndian) { wav.append(contentsOf: $0) }
        wav.append(Data(count: Int(dataSize)))
        return wav
    }

    private func ggResetAndRestartSideloadKeepAlive() {
        self.ggSilentKeepAlivePlayer?.stop()
        self.ggSilentKeepAlivePlayer = nil
        self.ggUpdateSideloadKeepAlive()
    }

    private func ggUpdateSideloadKeepAlive() {
        guard getenv("GG_SIDELOAD_FALLBACK") != nil else {
            return
        }
        self.ggEnsureKeepAliveObservers()
        self.ggUpdateEcoPulseState()

        if !self.inForeground && !self.hasActiveAudioSession && self.ggShouldKeepSideloadAlive() {
            if self.ggSilentKeepAlivePlayer == nil {
                let wav = self.ggBuildSilentWavData(durationSeconds: 180)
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
            if !self.hasActiveAudioSession {
                let _ = try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
            }
        }
    }

    private func updateAccounts("""
replace_once(wakeup_path, "    private func updateAccounts(", keep_alive_helper, "add eco-pulse and keep-alive helpers")

# 5) Disable tab-bar swipe completely + add optional folder swipe toggle
replace_once(
    "submodules/TelegramUI/Sources/TelegramRootController.swift",
    """        // The server's killswitch for swipes between tabs: any value turns them off, from the next swipe on.
        tabBarController.swipesBetweenTabsDisabled = { [weak self] in
            guard let self else {
                return false
            }
            return self.context.getAppConfigValue("ios_killswitch_disable_tab_swipe") != nil
        }""",
    """        // GHOST: disable horizontal swipes between root tabs so swiping chat rows always opens chat actions.
        tabBarController.swipesBetweenTabsDisabled = {
            return true
        }""",
    "disable tab bar swipe",
)

replace_once(
    "Ghostgram/GGHooks/UI/ChatList/GGChatListChromeHooks.swift",
    """    /// Policy: `false` turns off "swipe right to record a story" on the chat list.
    public static let storyCameraSwipe = GGHookPoint<(AccountContext) -> Bool?>("chatListChrome.storyCameraSwipe")""",
    """    /// Policy: `false` turns off "swipe right to record a story" on the chat list.
    public static let storyCameraSwipe = GGHookPoint<(AccountContext) -> Bool?>("chatListChrome.storyCameraSwipe")

    /// Policy: `false` turns off horizontal swiping between folders on the chat list so row swipe actions always trigger.
    public static let folderSwipe = GGHookPoint<(AccountContext) -> Bool?>("chatListChrome.folderSwipe")""",
    "add folderSwipe hook point",
)
replace_once(
    "Ghostgram/GGHooks/UI/ChatList/GGChatListChromeHooks.swift",
    """    public static func allowsStoryCameraSwipe(context: AccountContext) -> Bool {
        for handler in GGChatListChromeHooks.storyCameraSwipe.handlers {
            if let value = handler(context) {
                return value
            }
        }
        return true
    }
}""",
    """    public static func allowsStoryCameraSwipe(context: AccountContext) -> Bool {
        for handler in GGChatListChromeHooks.storyCameraSwipe.handlers {
            if let value = handler(context) {
                return value
            }
        }
        return true
    }

    public static func allowsFolderSwipe(context: AccountContext) -> Bool {
        for handler in GGChatListChromeHooks.folderSwipe.handlers {
            if let value = handler(context) {
                return value
            }
        }
        return true
    }
}""",
    "add allowsFolderSwipe helper",
)
replace_once(
    "Ghostgram/GGHooks/ChatListUI/GGChatListHooks.swift",
    """    for handler in GGChatListHooks.hidesSearchMessages.handlers {
        if handler(context, message) {
            return true
        }
    }
    return false
}""",
    """    for handler in GGChatListHooks.hidesSearchMessages.handlers {
        if handler(context, message) {
            return true
        }
    }
    return false
}

/// Forwarder for modules (e.g. ChatListV2Screen) that import ChatListUI without GGHooks directly.
public func ggAllowsChatListFolderSwipe(context: AccountContext) -> Bool {
    return GGChatListChromeHooks.allowsFolderSwipe(context: context)
}""",
    "add ggAllowsChatListFolderSwipe forwarder",
)
replace_once(
    "Ghostgram/Features/Interface/Sources/Settings/InterfaceSettings.swift",
    """    /// SG-B4.
    static let disableStoryCameraSwipe = GGSetting<Bool>("interface.chatList.disableStoryCameraSwipe", default: false)""",
    """    /// SG-B4.
    static let disableStoryCameraSwipe = GGSetting<Bool>("interface.chatList.disableStoryCameraSwipe", default: false)
    /// Disables horizontal swiping between folders so swiping chat rows always reveals row actions.
    static let disableFolderSwipe = GGSetting<Bool>("interface.chatList.disableFolderSwipe", default: false)""",
    "add disableFolderSwipe setting",
)
replace_once(
    "Ghostgram/Features/Interface/Sources/Settings/InterfaceSettings.swift",
    """        let _ = InterfaceSettings.disableStoryCameraSwipe""",
    """        let _ = InterfaceSettings.disableStoryCameraSwipe
        let _ = InterfaceSettings.disableFolderSwipe""",
    "declare disableFolderSwipe setting",
)
replace_once(
    "Ghostgram/Features/Interface/Sources/ChatList/GGChatListFeatures.swift",
    """        // SG-B4.
        GGChatListChromeHooks.storyCameraSwipe.register({ _ in
            return InterfaceSettings.disableStoryCameraSwipe.value ? false : nil
        })""",
    """        // SG-B4.
        GGChatListChromeHooks.storyCameraSwipe.register({ _ in
            return InterfaceSettings.disableStoryCameraSwipe.value ? false : nil
        })

        GGChatListChromeHooks.folderSwipe.register({ _ in
            return InterfaceSettings.disableFolderSwipe.value ? false : nil
        })""",
    "register folderSwipe hook",
)
replace_once(
    "Ghostgram/Features/Interface/Sources/Menu/InterfaceMenu.swift",
    """        GGMenuRegistry.register(GGMenuRow(id: "interface.chatList.swipeActions", section: main, order: 1100, title: { GGStrings.Interface.Menu.swipeActions }, kind: .choice(.global(InterfaceSettings.swipeActions), options: [
            GGMenuChoiceOption(value: "all", title: { GGStrings.Interface.Menu.swipeAll }),
            GGMenuChoiceOption(value: "noDelete", title: { GGStrings.Interface.Menu.swipeNoDelete }),
            GGMenuChoiceOption(value: "none", title: { GGStrings.Interface.Menu.swipeNone })
        ])))""",
    """        GGMenuRegistry.register(GGMenuRow(id: "interface.chatList.swipeActions", section: main, order: 1100, title: { GGStrings.Interface.Menu.swipeActions }, kind: .choice(.global(InterfaceSettings.swipeActions), options: [
            GGMenuChoiceOption(value: "all", title: { GGStrings.Interface.Menu.swipeAll }),
            GGMenuChoiceOption(value: "noDelete", title: { GGStrings.Interface.Menu.swipeNoDelete }),
            GGMenuChoiceOption(value: "none", title: { GGStrings.Interface.Menu.swipeNone })
        ])))
        GGMenuRegistry.register(GGMenuRow(id: "interface.chatList.disableFolderSwipe", section: main, order: 1150, title: {
            return GGLocalization.shared.languageCode == "ru" ? "Отключить свайп между папками" : "Disable Folder Swipe"
        }, subtitle: {
            return GGLocalization.shared.languageCode == "ru" ? "Свайп по тексту чата всегда открывает меню действий чата" : "Swiping chat text always opens chat swipe actions"
        }, kind: .toggle(.global(InterfaceSettings.disableFolderSwipe))))""",
    "register disableFolderSwipe menu row",
)
replace_once(
    "submodules/ChatListUI/Sources/ChatListControllerNode.swift",
    """            // Where this list is a tab and the tab bar takes swipes (compact, the horizontal bar), the swipe away from the
            // other folders at the first and the last one is the tab bar's, between tabs (`tabBarSwipeAllowedDirections`),
            // and so is every swipe without folders: the story camera's swipe gives way to it (with the rightward
            // direction gone at the first folder, `panGesture` never opens the camera). Anywhere else, as before.
            if let tabBarController = self.controller?.parent as? TabBarController, tabBarController.takesSwipesBetweenTabs {
                guard self.availableFilters.count > 1, self.canBeginHorizontalSwipe else {
                    return []
                }
                var directions: InteractiveTransitionGestureRecognizerDirections = [.leftCenter, .rightCenter]
                if self.availableFilters.first?.id == self.selectedId {
                    directions.remove(.rightCenter)
                }
                if self.availableFilters.last?.id == self.selectedId {
                    directions.remove(.leftCenter)
                }
                return directions
            }
            guard self.availableFilters.count > 1 || (self.controller?.isStoryPostingAvailable == true && !(self.context.sharedContext.callManager?.hasActiveCall ?? false)) else {
                return []
            }
            guard case .chatList(.root) = self.location else {
                return []
            }
            switch self.currentItemNode.visibleContentOffset() {
            case let .known(value):
                if value < -self.currentItemNode.tempTopInset {
                    return []
                }
            case .none, .unknown:
                break
            }
            if !self.currentItemNode.isNavigationInAFinalState {
                return []
            }
            if self.currentItemNode.isDragging || self.currentItemNode.isDeceleratingAfterTracking {
                if self.availableFilters.count <= 1 {
                    return []
                } else if self.availableFilters.first?.id == self.selectedId {
                    return [.leftCenter]
                }
            }
            if self.availableFilters.count > 1 {
                return [.leftCenter, .rightCenter]
            } else {
                return [.rightEdge]
            }""",
    """            let allowFolders = self.availableFilters.count > 1 && GGChatListChromeHooks.allowsFolderSwipe(context: self.context)
            // Where this list is a tab and the tab bar takes swipes (compact, the horizontal bar), the swipe away from the
            // other folders at the first and the last one is the tab bar's, between tabs (`tabBarSwipeAllowedDirections`),
            // and so is every swipe without folders: the story camera's swipe gives way to it (with the rightward
            // direction gone at the first folder, `panGesture` never opens the camera). Anywhere else, as before.
            if let tabBarController = self.controller?.parent as? TabBarController, tabBarController.takesSwipesBetweenTabs {
                guard allowFolders, self.canBeginHorizontalSwipe else {
                    return []
                }
                var directions: InteractiveTransitionGestureRecognizerDirections = [.leftCenter, .rightCenter]
                if self.availableFilters.first?.id == self.selectedId {
                    directions.remove(.rightCenter)
                }
                if self.availableFilters.last?.id == self.selectedId {
                    directions.remove(.leftCenter)
                }
                return directions
            }
            guard allowFolders || (self.controller?.isStoryPostingAvailable == true && !(self.context.sharedContext.callManager?.hasActiveCall ?? false)) else {
                return []
            }
            guard case .chatList(.root) = self.location else {
                return []
            }
            switch self.currentItemNode.visibleContentOffset() {
            case let .known(value):
                if value < -self.currentItemNode.tempTopInset {
                    return []
                }
            case .none, .unknown:
                break
            }
            if !self.currentItemNode.isNavigationInAFinalState {
                return []
            }
            if self.currentItemNode.isDragging || self.currentItemNode.isDeceleratingAfterTracking {
                if !allowFolders {
                    return []
                } else if self.availableFilters.first?.id == self.selectedId {
                    return [.leftCenter]
                }
            }
            if allowFolders {
                return [.leftCenter, .rightCenter]
            } else {
                return [.rightEdge]
            }""",
    "respect folderSwipe hook in ChatListControllerNode",
)
replace_once(
    "submodules/TelegramUI/Components/ChatList/ChatListV2Screen/Sources/ChatListV2ScreenComponent.swift",
    """            let directions = chatListV2PagerDirections(
                folderCount: order.count,
                storyPostingAvailable: (self.environment?.controller() as? ChatListV2Screen)?.isStoryPostingAvailable ?? false,""",
    """            let directions = chatListV2PagerDirections(
                folderCount: ggAllowsChatListFolderSwipe(context: component.context) ? order.count : 1,
                storyPostingAvailable: (self.environment?.controller() as? ChatListV2Screen)?.isStoryPostingAvailable ?? false,""",
    "respect folderSwipe hook in ChatListV2ScreenComponent",
)

# 6) Full settings export/import + manual client updater screen
replace_once(
    "Ghostgram/GGSettingsUI/Sources/GGSettingsUI.swift",
    """/// Screens that live above this module in the dependency graph. Filled at launch from TelegramUI
/// (W1-2 / orchestrator, see USAGE.md). A `nil` closure hides the row that needs it.
public final class GGSettingsUIEnvironment {
    public static let shared = GGSettingsUIEnvironment()

    /// Telegram's own language screen (`SettingsUI.LocalizationListController`), linked from
    /// «Настройки Ghostgram › Язык»: Ghostgram's language follows Telegram's by default.
    public var makeTelegramLanguageController: ((AccountContext) -> ViewController)?

    private init() {
    }
}""",
    """/// Summary row for a Telegram settings category or asset group included in a full backup.
public struct GGTelegramBackupCategorySummary: Equatable {
    public let title: String
    public let detail: String

    public init(title: String, detail: String) {
        self.title = title
        self.detail = detail
    }
}

/// Screens that live above this module in the dependency graph. Filled at launch from TelegramUI
/// (W1-2 / orchestrator, see USAGE.md). A `nil` closure hides the row that needs it.
public final class GGSettingsUIEnvironment {
    public static let shared = GGSettingsUIEnvironment()

    /// Telegram's own language screen (`SettingsUI.LocalizationListController`), linked from
    /// «Настройки Ghostgram › Язык»: Ghostgram's language follows Telegram's by default.
    public var makeTelegramLanguageController: ((AccountContext) -> ViewController)?

    /// Full settings backup hooks wired from TelegramUI (`GGFullSettingsBackup`).
    public var exportTelegramBackup: ((AccountContext, Bool, @escaping ([String: Any]) -> Void) -> Void)?
    public var previewTelegramBackup: (([String: Any]) -> [GGTelegramBackupCategorySummary])?
    public var applyTelegramBackup: ((AccountContext, [String: Any], @escaping (Bool) -> Void) -> Void)?

    private init() {
    }
}""",
    "add full backup hooks to GGSettingsUIEnvironment",
)
replace_once(
    "Ghostgram/GGHooks/TelegramUI/GGTelegramUIHooks.swift",
    """    // Screens GGSettingsUI can not link itself (it sits below SettingsUI).
    GGSettingsUIEnvironment.shared.makeTelegramLanguageController = { context in
        return LocalizationListController(context: context)
    }""",
    """    // Screens GGSettingsUI can not link itself (it sits below SettingsUI).
    GGSettingsUIEnvironment.shared.makeTelegramLanguageController = { context in
        return LocalizationListController(context: context)
    }
    GGFullSettingsBackup.register()""",
    "register GGFullSettingsBackup on launch",
)

gg_data_screens_swift = 'import Foundation\nimport UIKit\nimport UniformTypeIdentifiers\nimport Display\nimport SwiftSignalKit\nimport TelegramCore\nimport TelegramPresentationData\nimport AccountContext\nimport ItemListUI\nimport PresentationDataUtils\nimport GGCore\n\n// W1-3\'s own rows: «Настройки Ghostgram» (language, export / import with a diff / reset) and\n// «О приложении» (version, links, license). Data operations are GGCore\'s (W1-1); this is the UI.\n\nprivate let ggSourceCodeUrl = "https://github.com/u4100354-gif/ghostgram"\nprivate let ggLatestReleaseApiUrl = "https://api.github.com/repos/u4100354-gif/ghostgram/releases/latest"\nprivate let ggRepoJsonUrl = "https://raw.githubusercontent.com/u4100354-gif/ghostgram/main/repo.json"\nprivate let ggImportMaximumFileSize = 32 * 1024 * 1024\n\nfunc ggRegisterBuiltInRows() {\n    // Language: "" follows Telegram, otherwise one of the languages that have Ghostgram strings.\n    GGMenuRegistry.register(GGMenuRow(\n        id: "menu.language",\n        section: .ghostgramSettingsLanguage,\n        order: 100,\n        title: { GGStrings.Menu.Settings.language },\n        icon: .bundle("Chat/Context Menu/Translate"),\n        kind: .choice(.global(GGLocalization.languageOverride), options: ggLanguageOptions())\n    ))\n    GGMenuRegistry.register(GGMenuRow(\n        id: "menu.telegramLanguage",\n        section: .ghostgramSettingsLanguage,\n        order: 200,\n        title: { GGStrings.Menu.Settings.telegramLanguage },\n        icon: .bundle("Chat/Context Menu/Globe"),\n        kind: .action({ menuContext in\n            if let controller = GGSettingsUIEnvironment.shared.makeTelegramLanguageController?(menuContext.context) {\n                menuContext.push(controller)\n            }\n        }),\n        isVisible: { _ in\n            return GGSettingsUIEnvironment.shared.makeTelegramLanguageController != nil\n        }\n    ))\n\n    GGMenuRegistry.register(GGMenuRow(\n        id: "menu.export",\n        section: .ghostgramSettingsData,\n        order: 100,\n        title: { GGStrings.Menu.Settings.exportSettings },\n        subtitle: { GGStrings.Menu.Settings.exportInfo },\n        icon: .bundle("Chat/Context Menu/Share"),\n        kind: .action({ menuContext in\n            ggExportSettings(menuContext: menuContext)\n        })\n    ))\n    GGMenuRegistry.register(GGMenuRow(\n        id: "menu.import",\n        section: .ghostgramSettingsData,\n        order: 200,\n        title: { GGStrings.Menu.Settings.importSettings },\n        subtitle: { GGStrings.Menu.Settings.importInfo },\n        icon: .bundle("Chat/Context Menu/Download"),\n        kind: .action({ menuContext in\n            ggPickSettingsFile(menuContext: menuContext)\n        })\n    ))\n    GGMenuRegistry.register(GGMenuRow(\n        id: "menu.reset",\n        section: .ghostgramSettingsData,\n        order: 300,\n        title: { GGStrings.Menu.Settings.reset },\n        kind: .action({ menuContext in\n            ggConfirmResetAll(menuContext: menuContext)\n        }),\n        isDestructive: true\n    ))\n\n    GGMenuRegistry.register(GGMenuRow(\n        id: "menu.more.updates",\n        section: .moreTabs,\n        order: 450,\n        title: {\n            return GGLocalization.shared.languageCode == "ru" ? "Обновление клиента" : "App Updates"\n        },\n        subtitle: {\n            return GGLocalization.shared.languageCode == "ru"\n                ? "Скачать новую сборку для установки поверх в iApps Store"\n                : "Download latest IPA to update in-place via iApps Store"\n        },\n        icon: .bundle("Chat/Context Menu/Download"),\n        kind: .action({ menuContext in\n            menuContext.push(ggMakeClientUpdateController(menuContext: menuContext))\n        })\n    ))\n\n    GGMenuRegistry.register(GGMenuRow(\n        id: "menu.about.version",\n        section: .aboutInfo,\n        order: 100,\n        title: { GGStrings.Menu.About.version },\n        icon: .ghost,\n        kind: .action({ menuContext in\n            UIPasteboard.general.string = ggAppVersionString()\n            menuContext.presentToast(GGStrings.Menu.About.versionCopied)\n        }),\n        label: { _ in\n            return ggAppVersionString()\n        }\n    ))\n    for (index, link) in ggMenuLinks.enumerated() {\n        let id = link.id\n        let url = link.url\n        let username = link.username\n        GGMenuRegistry.register(GGMenuRow(\n            id: "menu.about.\\(id)",\n            section: .aboutLinks,\n            order: (index + 1) * 100,\n            title: {\n                return ggMenuLinkTitle(id)\n            },\n            icon: link.icon,\n            kind: .action({ menuContext in\n                menuContext.openTelegramLink(url)\n            }),\n            label: { _ in\n                return username\n            }\n        ))\n    }\n    GGMenuRegistry.register(GGMenuRow(\n        id: "menu.about.source",\n        section: .aboutLicense,\n        order: 100,\n        title: { GGStrings.Menu.About.sourceCode },\n        icon: .bundle("Chat/Context Menu/Browser"),\n        kind: .action({ menuContext in\n            menuContext.context.sharedContext.applicationBindings.openUrl(ggSourceCodeUrl)\n        })\n    ))\n}\n\n/// Ghostgram\'s languages (owner\'s decision: en, ru, uk, ar). Names are resolved at display time,\n/// so registering the row at launch does not parse every string table.\nprivate let ggMenuLanguageCodes = ["en", "ru", "uk", "ar"]\n\nprivate func ggLanguageOptions() -> [GGMenuChoiceOption] {\n    var options: [GGMenuChoiceOption] = [GGMenuChoiceOption(value: "", title: { GGStrings.Core.Language.followTelegram })]\n    for code in ggMenuLanguageCodes {\n        options.append(GGMenuChoiceOption(value: code, title: {\n            return GGLocalization.shared.availableLanguages.first(where: { $0.code == code })?.nativeName ?? code\n        }))\n    }\n    return options\n}\n\n// MARK: - Export\n\n/// Export full backup (Ghostgram + Telegram settings + custom assets). Prompts whether to include proxies.\nprivate func ggExportSettings(menuContext: GGMenuContext) {\n    if GGSettingsUIEnvironment.shared.exportTelegramBackup == nil {\n        ggWriteAndShareSettingsExport(data: GGSettingsStore.shared.exportData(accounts: GGSettingsStore.shared.registeredAccounts), filePrefix: "spectre-settings", menuContext: menuContext)\n        return\n    }\n    let isRu = GGLocalization.shared.languageCode == "ru"\n    let presentationData = menuContext.presentationData\n    let title = isRu ? "Экспорт настроек" : "Export Settings"\n    let text = isRu\n        ? "Сохранить все настройки Spectre и Telegram (язык, тема, уведомления, медиа, чаты, шрифты и фоны). Включить настройки прокси (MTProto / SOCKS5 / VLESS)?"\n        : "Save all Spectre and Telegram settings (language, theme, notifications, media, chats, fonts & backgrounds). Include proxy settings (MTProto / SOCKS5 / VLESS)?"\n    let withProxyTitle = isRu ? "С прокси" : "Include Proxies"\n    let withoutProxyTitle = isRu ? "Без прокси" : "Without Proxies"\n\n    menuContext.present(textAlertController(context: menuContext.context, title: title, text: text, actions: [\n        TextAlertAction(type: .defaultAction, title: withProxyTitle, action: {\n            ggPerformFullSettingsExport(menuContext: menuContext, includeProxies: true)\n        }),\n        TextAlertAction(type: .genericAction, title: withoutProxyTitle, action: {\n            ggPerformFullSettingsExport(menuContext: menuContext, includeProxies: false)\n        }),\n        TextAlertAction(type: .genericAction, title: presentationData.strings.Common_Cancel, action: {})\n    ]))\n}\n\nprivate func ggStripProxyKeys(from dictionary: [String: Any]) -> [String: Any] {\n    var result: [String: Any] = [:]\n    for (key, value) in dictionary {\n        let lower = key.lowercased()\n        if lower.contains("vpn") || lower.contains("vless") || lower.contains("proxy") {\n            continue\n        }\n        result[key] = value\n    }\n    return result\n}\n\nprivate func ggPerformFullSettingsExport(menuContext: GGMenuContext, includeProxies: Bool) {\n    let store = GGSettingsStore.shared\n    let baseData = store.exportData(accounts: store.registeredAccounts)\n    guard let exportTelegram = GGSettingsUIEnvironment.shared.exportTelegramBackup else {\n        ggWriteAndShareSettingsExport(data: baseData, filePrefix: "spectre-settings", menuContext: menuContext)\n        return\n    }\n\n    exportTelegram(menuContext.context, includeProxies) { telegramBackup in\n        Queue.concurrentDefaultQueue().async {\n            var finalData = baseData\n            if var root = (try? JSONSerialization.jsonObject(with: baseData, options: [])) as? [String: Any] {\n                if !includeProxies {\n                    if let global = root["global"] as? [String: Any] {\n                        root["global"] = ggStripProxyKeys(from: global)\n                    }\n                    if let appGroup = root["appGroup"] as? [String: Any] {\n                        root["appGroup"] = ggStripProxyKeys(from: appGroup)\n                    }\n                    if let accounts = root["accounts"] as? [String: Any] {\n                        var cleanedAccounts: [String: Any] = [:]\n                        for (accKey, accVal) in accounts {\n                            if let accDict = accVal as? [String: Any] {\n                                cleanedAccounts[accKey] = ggStripProxyKeys(from: accDict)\n                            } else {\n                                cleanedAccounts[accKey] = accVal\n                            }\n                        }\n                        root["accounts"] = cleanedAccounts\n                    }\n                }\n                root["telegramBackup"] = telegramBackup\n                if let merged = try? JSONSerialization.data(withJSONObject: root, options: [.sortedKeys]) {\n                    finalData = merged\n                }\n            }\n            Queue.mainQueue().async {\n                ggWriteAndShareSettingsExport(data: finalData, filePrefix: "spectre-full-backup", menuContext: menuContext)\n            }\n        }\n    }\n}\n\nprivate func ggWriteAndShareSettingsExport(data: Data, filePrefix: String, menuContext: GGMenuContext) {\n    let formatter = DateFormatter()\n    formatter.locale = Locale(identifier: "en_US_POSIX")\n    formatter.dateFormat = "yyyy-MM-dd"\n    let fileName = "\\(filePrefix)-\\(formatter.string(from: Date())).json"\n\n    Queue.concurrentDefaultQueue().async {\n        let directory = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("ghostgram-export", isDirectory: true)\n        let fileManager = FileManager.default\n        try? fileManager.removeItem(at: directory)\n        try? fileManager.createDirectory(at: directory, withIntermediateDirectories: true)\n        let url = directory.appendingPathComponent(fileName)\n        let written = (try? data.write(to: url, options: .atomic)) != nil\n        Queue.mainQueue().async {\n            guard written else {\n                menuContext.presentToast(GGStrings.Menu.Settings.exportFailed)\n                return\n            }\n            let activityController = UIActivityViewController(activityItems: [url], applicationActivities: nil)\n            activityController.completionWithItemsHandler = { _, _, _, _ in\n                Queue.concurrentDefaultQueue().async {\n                    try? FileManager.default.removeItem(at: directory)\n                }\n            }\n            menuContext.presentNative(activityController)\n        }\n    }\n}\n\n// MARK: - Import\n\n/// `UIDocumentPickerViewController` holds its delegate weakly; this one keeps itself alive until a callback.\nprivate final class GGDocumentPickerDelegate: NSObject, UIDocumentPickerDelegate {\n    private let completion: (URL?) -> Void\n    private var lifetime: GGDocumentPickerDelegate?\n\n    init(completion: @escaping (URL?) -> Void) {\n        self.completion = completion\n        super.init()\n        self.lifetime = self\n    }\n\n    func documentPicker(_ controller: UIDocumentPickerViewController, didPickDocumentsAt urls: [URL]) {\n        self.completion(urls.first)\n        self.lifetime = nil\n    }\n\n    func documentPickerWasCancelled(_ controller: UIDocumentPickerViewController) {\n        self.completion(nil)\n        self.lifetime = nil\n    }\n}\n\nprivate func ggPickSettingsFile(menuContext: GGMenuContext) {\n    let picker = UIDocumentPickerViewController(forOpeningContentTypes: [UTType.json, UTType.data], asCopy: true)\n    picker.allowsMultipleSelection = false\n    let delegate = GGDocumentPickerDelegate(completion: { url in\n        guard let url else {\n            return\n        }\n        // The picked copy lives in our tmp/Inbox: read it off the main thread and delete it right away.\n        Queue.concurrentDefaultQueue().async {\n            var data: Data?\n            let size = (try? FileManager.default.attributesOfItem(atPath: url.path)[.size] as? NSNumber)?.intValue ?? 0\n            if size > 0 && size <= ggImportMaximumFileSize {\n                data = try? Data(contentsOf: url)\n            }\n            try? FileManager.default.removeItem(at: url)\n            Queue.mainQueue().async {\n                ggPreviewImport(data: data, menuContext: menuContext)\n            }\n        }\n    })\n    picker.delegate = delegate\n    menuContext.presentNative(picker)\n}\n\nprivate func ggPreviewImport(data: Data?, menuContext: GGMenuContext) {\n    guard let data else {\n        menuContext.presentToast(GGSettingsImportError.invalidFormat.localizedText)\n        return\n    }\n    let diff: GGSettingsImportDiff\n    do {\n        diff = try GGSettingsStore.shared.importPreview(data)\n    } catch let error as GGSettingsImportError {\n        menuContext.presentToast(error.localizedText)\n        return\n    } catch {\n        menuContext.presentToast(GGSettingsImportError.invalidFormat.localizedText)\n        return\n    }\n    let telegramBackup: [String: Any]?\n    if let root = (try? JSONSerialization.jsonObject(with: data, options: [])) as? [String: Any],\n       let tb = root["telegramBackup"] as? [String: Any] {\n        telegramBackup = tb\n    } else {\n        telegramBackup = nil\n    }\n    let telegramSummaries = telegramBackup.flatMap { GGSettingsUIEnvironment.shared.previewTelegramBackup?($0) } ?? []\n\n    if diff.isEmpty && telegramSummaries.isEmpty {\n        menuContext.presentToast(GGStrings.Menu.Settings.importNoChanges)\n        return\n    }\n    menuContext.push(ggMakeImportDiffController(diff: diff, telegramBackup: telegramBackup, telegramSummaries: telegramSummaries, menuContext: menuContext))\n}\n\n/// Compact JSON of a value → what a person reads.\nprivate func ggImportValueText(_ json: String) -> String {\n    switch json {\n    case "true":\n        return GGStrings.Menu.Settings.valueOn\n    case "false":\n        return GGStrings.Menu.Settings.valueOff\n    case "null", "":\n        return "—"\n    default:\n        break\n    }\n    var text = json\n    if text.count >= 2 && text.hasPrefix("\\"") && text.hasSuffix("\\"") {\n        text = String(text.dropFirst().dropLast())\n    }\n    if text.count > 48 {\n        text = String(text.prefix(47)) + "…"\n    }\n    return text\n}\n\nprivate enum GGImportDiffEntry: ItemListNodeEntry {\n    case changesHeader(String)\n    case change(index: Int, title: String, detail: String, scope: String?)\n    case notes(String)\n    case telegramHeader(String)\n    case telegramItem(index: Int, title: String, detail: String)\n    case apply(String)\n\n    var section: ItemListSectionId {\n        switch self {\n        case .changesHeader, .change, .notes:\n            return 0\n        case .telegramHeader, .telegramItem:\n            return 1\n        case .apply:\n            return 2\n        }\n    }\n\n    var stableId: Int {\n        switch self {\n        case .changesHeader:\n            return 0\n        case let .change(index, _, _, _):\n            return 1 + index\n        case .notes:\n            return 100_000\n        case .telegramHeader:\n            return 200_000\n        case let .telegramItem(index, _, _):\n            return 200_001 + index\n        case .apply:\n            return Int.max\n        }\n    }\n\n    static func <(lhs: GGImportDiffEntry, rhs: GGImportDiffEntry) -> Bool {\n        return lhs.stableId < rhs.stableId\n    }\n\n    func item(presentationData: ItemListPresentationData, arguments: Any) -> ListViewItem {\n        let apply = arguments as! () -> Void\n        switch self {\n        case let .changesHeader(text):\n            return ItemListSectionHeaderItem(presentationData: presentationData, text: text.uppercased(), sectionId: self.section)\n        case let .change(_, title, detail, scope):\n            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: scope ?? "", labelStyle: .text, additionalDetailLabel: detail, sectionId: self.section, style: .blocks, disclosureStyle: .none, action: nil)\n        case let .notes(text):\n            return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)\n        case let .telegramHeader(text):\n            return ItemListSectionHeaderItem(presentationData: presentationData, text: text.uppercased(), sectionId: self.section)\n        case let .telegramItem(_, title, detail):\n            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: detail, labelStyle: .text, sectionId: self.section, style: .blocks, disclosureStyle: .none, action: nil)\n        case let .apply(title):\n            return ItemListActionItem(presentationData: presentationData, systemStyle: .glass, title: title, kind: .generic, alignment: .center, sectionId: self.section, style: .blocks, action: {\n                apply()\n            })\n        }\n    }\n}\n\nprivate func ggMakeImportDiffController(diff: GGSettingsImportDiff, telegramBackup: [String: Any]?, telegramSummaries: [GGTelegramBackupCategorySummary], menuContext: GGMenuContext) -> ViewController {\n    let context = menuContext.context\n    var dismissImpl: (() -> Void)?\n    let apply: () -> Void = {\n        if !diff.changes.isEmpty {\n            GGSettingsStore.shared.applyImport(diff)\n        }\n        if let telegramBackup, !telegramSummaries.isEmpty, let applyTelegram = GGSettingsUIEnvironment.shared.applyTelegramBackup {\n            applyTelegram(context, telegramBackup) { _ in\n                dismissImpl?()\n                let isRu = GGLocalization.shared.languageCode == "ru"\n                menuContext.presentToast(isRu ? "Все настройки импортированы" : "All settings imported")\n            }\n        } else {\n            dismissImpl?()\n            menuContext.presentToast(GGStrings.Menu.Settings.importDone)\n        }\n    }\n\n    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, GGLocalization.shared.languageCodeSignal)\n    |> map { presentationData, _ -> (ItemListControllerState, (ItemListNodeState, () -> Void)) in\n        let storage = GGMenuStorage.shared\n        var entries: [GGImportDiffEntry] = []\n        if !diff.changes.isEmpty {\n            entries.append(.changesHeader(GGStrings.Menu.Settings.importChanges(count: diff.changes.count)))\n            for (index, change) in diff.changes.enumerated() {\n                var title = change.key\n                if let row = storage.row(forSettingKey: change.key) {\n                    title = row.title()\n                    // A child of «Скрыть в сообщениях» is «Время» on its own: name its group too.\n                    if let groupId = storage.groupByChildId[row.id], let group = storage.rowsById[groupId] {\n                        title = group.title() + " › " + title\n                    }\n                }\n                let scope: String?\n                switch change.scope {\n                case .account:\n                    scope = GGStrings.Menu.Settings.scopeAccount\n                case .global, .appGroup:\n                    scope = nil\n                }\n                entries.append(.change(index: index, title: title, detail: "\\(ggImportValueText(change.oldValue)) → \\(ggImportValueText(change.newValue))", scope: scope))\n            }\n        }\n        var notes: [String] = []\n        if !diff.skippedKeys.isEmpty {\n            notes.append(GGStrings.Menu.Settings.importSkipped(count: diff.skippedKeys.count))\n        }\n        if !diff.unknownKeys.isEmpty {\n            notes.append(GGStrings.Menu.Settings.importUnknown(count: diff.unknownKeys.count))\n        }\n        if !diff.unmatchedAccounts.isEmpty {\n            notes.append(GGStrings.Menu.Settings.importUnmatchedAccounts(count: diff.unmatchedAccounts.count))\n        }\n        if !notes.isEmpty {\n            entries.append(.notes(notes.joined(separator: "\\n")))\n        }\n        if !telegramSummaries.isEmpty {\n            let isRu = GGLocalization.shared.languageCode == "ru"\n            entries.append(.telegramHeader(isRu ? "Настройки Telegram и файлы" : "Telegram Settings & Files"))\n            for (index, summary) in telegramSummaries.enumerated() {\n                entries.append(.telegramItem(index: index, title: summary.title, detail: summary.detail))\n            }\n        }\n        entries.append(.apply(GGStrings.Menu.Settings.importApply))\n\n        let controllerState = ItemListControllerState(presentationData: ItemListPresentationData(presentationData), title: .text(GGStrings.Menu.Settings.importTitle), leftNavigationButton: nil, rightNavigationButton: nil, backNavigationButton: ItemListBackButton(title: presentationData.strings.Common_Back), animateChanges: false)\n        let listState = ItemListNodeState(presentationData: ItemListPresentationData(presentationData), entries: entries, style: .blocks, animateChanges: false)\n        return (controllerState, (listState, apply))\n    }\n\n    let controller = ItemListController(context: context, state: signal)\n    dismissImpl = { [weak controller] in\n        if let navigationController = controller?.navigationController as? NavigationController {\n            let _ = navigationController.popViewController(animated: true)\n        }\n    }\n    return controller\n}\n\n// MARK: - Reset\n\nprivate func ggConfirmResetAll(menuContext: GGMenuContext) {\n    let presentationData = menuContext.presentationData\n    menuContext.present(textAlertController(context: menuContext.context, title: GGStrings.Menu.Settings.resetTitle, text: GGStrings.Menu.Settings.resetText, actions: [\n        TextAlertAction(type: .genericAction, title: presentationData.strings.Common_Cancel, action: {}),\n        TextAlertAction(type: .destructiveAction, title: GGStrings.Menu.Settings.resetConfirm, action: {\n            let store = GGSettingsStore.shared\n            store.resetAll(accounts: store.registeredAccounts)\n            menuContext.presentToast(GGStrings.Menu.Settings.resetDone)\n        })\n    ]))\n}\n\n// MARK: - Manual Client Updates (On-Demand Only, Zero Background Traffic)\n\nprivate struct GGClientReleaseInfo: Equatable {\n    let tagName: String\n    let displayName: String\n    let buildNumber: Int\n    let ipaUrl: URL\n    let ipaSizeBytes: Int64\n    let releaseNotes: String\n}\n\nprivate enum GGClientUpdateState: Equatable {\n    case idle\n    case checking\n    case loaded(GGClientReleaseInfo)\n    case downloading(info: GGClientReleaseInfo, progress: Double, writtenBytes: Int64, totalBytes: Int64)\n    case failed(String)\n}\n\nprivate final class GGIpaDownloadController: NSObject, URLSessionDownloadDelegate {\n    private var session: URLSession?\n    private var task: URLSessionDownloadTask?\n    private let onProgress: (Double, Int64, Int64) -> Void\n    private let onComplete: (Result<URL, Error>) -> Void\n\n    init(\n        onProgress: @escaping (Double, Int64, Int64) -> Void,\n        onComplete: @escaping (Result<URL, Error>) -> Void\n    ) {\n        self.onProgress = onProgress\n        self.onComplete = onComplete\n        super.init()\n    }\n\n    func start(url: URL) {\n        self.cancel()\n        let config = URLSessionConfiguration.ephemeral\n        config.timeoutIntervalForRequest = 30\n        config.timeoutIntervalForResource = 600\n        let session = URLSession(configuration: config, delegate: self, delegateQueue: nil)\n        self.session = session\n        var request = URLRequest(url: url)\n        request.setValue("Spectre-iOS", forHTTPHeaderField: "User-Agent")\n        let task = session.downloadTask(with: request)\n        self.task = task\n        task.resume()\n    }\n\n    func cancel() {\n        self.task?.cancel()\n        self.task = nil\n        self.session?.invalidateAndCancel()\n        self.session = nil\n    }\n\n    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didWriteData bytesWritten: Int64, totalBytesWritten: Int64, totalBytesExpectedToWrite: Int64) {\n        let ratio = totalBytesExpectedToWrite > 0 ? min(1.0, max(0.0, Double(totalBytesWritten) / Double(totalBytesExpectedToWrite))) : 0.0\n        Queue.mainQueue().async {\n            self.onProgress(ratio, totalBytesWritten, totalBytesExpectedToWrite)\n        }\n    }\n\n    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didFinishDownloadingTo location: URL) {\n        let dir = URL(fileURLWithPath: NSTemporaryDirectory(), isDirectory: true)\n            .appendingPathComponent("ghostgram-update", isDirectory: true)\n        let fm = FileManager.default\n        try? fm.removeItem(at: dir)\n        try? fm.createDirectory(at: dir, withIntermediateDirectories: true)\n        let dst = dir.appendingPathComponent("Spectre.ipa")\n        do {\n            try fm.moveItem(at: location, to: dst)\n            Queue.mainQueue().async {\n                self.session?.finishTasksAndInvalidate()\n                self.session = nil\n                self.task = nil\n                self.onComplete(.success(dst))\n            }\n        } catch {\n            Queue.mainQueue().async {\n                self.session?.finishTasksAndInvalidate()\n                self.session = nil\n                self.task = nil\n                self.onComplete(.failure(error))\n            }\n        }\n    }\n\n    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {\n        guard let error else {\n            return\n        }\n        let nsError = error as NSError\n        if nsError.domain == NSURLErrorDomain && nsError.code == NSURLErrorCancelled {\n            return\n        }\n        Queue.mainQueue().async {\n            self.session?.finishTasksAndInvalidate()\n            self.session = nil\n            self.task = nil\n            self.onComplete(.failure(error))\n        }\n    }\n}\n\nprivate func ggExtractBuildNumber(from text: String) -> Int {\n    if let range = text.range(of: #"-b(\\d+)"#, options: .regularExpression) {\n        let digits = text[range].dropFirst(2)\n        if let val = Int(digits) {\n            return val\n        }\n    }\n    if let range = text.range(of: #"\\((\\d{3,})\\)"#, options: .regularExpression) {\n        let digits = text[range].dropFirst().dropLast()\n        if let val = Int(digits) {\n            return val\n        }\n    }\n    return 0\n}\n\nprivate func ggFormatMegabytes(_ bytes: Int64) -> String {\n    let mb = Double(max(0, bytes)) / (1024.0 * 1024.0)\n    return String(format: "%.1f MB", mb)\n}\n\nprivate final class GGClientUpdateArguments {\n    let checkNow: () -> Void\n    let downloadIpa: (GGClientReleaseInfo) -> Void\n    let cancelDownload: () -> Void\n    let copyRepoUrl: () -> Void\n\n    init(\n        checkNow: @escaping () -> Void,\n        downloadIpa: @escaping (GGClientReleaseInfo) -> Void,\n        cancelDownload: @escaping () -> Void,\n        copyRepoUrl: @escaping () -> Void\n    ) {\n        self.checkNow = checkNow\n        self.downloadIpa = downloadIpa\n        self.cancelDownload = cancelDownload\n        self.copyRepoUrl = copyRepoUrl\n    }\n}\n\nprivate enum GGClientUpdateEntry: ItemListNodeEntry {\n    case statusHeader(String)\n    case currentVersion(title: String, value: String)\n    case latestVersion(title: String, value: String)\n    case releaseNotes(String)\n    case actionsHeader(String)\n    case downloadAction(title: String, info: GGClientReleaseInfo)\n    case cancelDownloadAction(String)\n    case checkAction(String)\n    case repoHeader(String)\n    case copyRepoAction(String)\n    case repoFooter(String)\n\n    var section: ItemListSectionId {\n        switch self {\n        case .statusHeader, .currentVersion, .latestVersion, .releaseNotes:\n            return 0\n        case .actionsHeader, .downloadAction, .cancelDownloadAction, .checkAction:\n            return 1\n        case .repoHeader, .copyRepoAction, .repoFooter:\n            return 2\n        }\n    }\n\n    var stableId: Int {\n        switch self {\n        case .statusHeader: return 0\n        case .currentVersion: return 1\n        case .latestVersion: return 2\n        case .releaseNotes: return 3\n        case .actionsHeader: return 10\n        case .downloadAction: return 11\n        case .cancelDownloadAction: return 12\n        case .checkAction: return 13\n        case .repoHeader: return 20\n        case .copyRepoAction: return 21\n        case .repoFooter: return 22\n        }\n    }\n\n    static func < (lhs: GGClientUpdateEntry, rhs: GGClientUpdateEntry) -> Bool {\n        return lhs.stableId < rhs.stableId\n    }\n\n    func item(presentationData: ItemListPresentationData, arguments: Any) -> ListViewItem {\n        let args = arguments as! GGClientUpdateArguments\n        switch self {\n        case let .statusHeader(text):\n            return ItemListSectionHeaderItem(presentationData: presentationData, text: text.uppercased(), sectionId: self.section)\n        case let .currentVersion(title, value):\n            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: value, labelStyle: .text, sectionId: self.section, style: .blocks, disclosureStyle: .none, action: nil)\n        case let .latestVersion(title, value):\n            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: value, labelStyle: .text, sectionId: self.section, style: .blocks, disclosureStyle: .none, action: nil)\n        case let .releaseNotes(text):\n            return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)\n        case let .actionsHeader(text):\n            return ItemListSectionHeaderItem(presentationData: presentationData, text: text.uppercased(), sectionId: self.section)\n        case let .downloadAction(title, info):\n            return ItemListActionItem(presentationData: presentationData, systemStyle: .glass, title: title, kind: .generic, alignment: .natural, sectionId: self.section, style: .blocks, action: {\n                args.downloadIpa(info)\n            })\n        case let .cancelDownloadAction(title):\n            return ItemListActionItem(presentationData: presentationData, systemStyle: .glass, title: title, kind: .destructive, alignment: .natural, sectionId: self.section, style: .blocks, action: {\n                args.cancelDownload()\n            })\n        case let .checkAction(title):\n            return ItemListActionItem(presentationData: presentationData, systemStyle: .glass, title: title, kind: .generic, alignment: .natural, sectionId: self.section, style: .blocks, action: {\n                args.checkNow()\n            })\n        case let .repoHeader(text):\n            return ItemListSectionHeaderItem(presentationData: presentationData, text: text.uppercased(), sectionId: self.section)\n        case let .copyRepoAction(title):\n            return ItemListActionItem(presentationData: presentationData, systemStyle: .glass, title: title, kind: .generic, alignment: .natural, sectionId: self.section, style: .blocks, action: {\n                args.copyRepoUrl()\n            })\n        case let .repoFooter(text):\n            return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)\n        }\n    }\n}\n\nprivate func ggMakeClientUpdateController(menuContext: GGMenuContext) -> ViewController {\n    let context = menuContext.context\n    let statePromise = ValuePromise<GGClientUpdateState>(.idle, ignoreRepeated: true)\n    let localShortVersion = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "?"\n    let localBuildString = (Bundle.main.infoDictionary?["CFBundleVersion"] as? String) ?? "0"\n    let localBuildInt = Int(localBuildString) ?? 0\n    let localBundleId = Bundle.main.bundleIdentifier ?? "com.ghostgram.app"\n\n    var activeDownloader: GGIpaDownloadController?\n    weak var controllerRef: ViewController?\n\n    let checkLatestRelease: () -> Void = {\n        activeDownloader?.cancel()\n        activeDownloader = nil\n        statePromise.set(.checking)\n\n        guard let url = URL(string: ggLatestReleaseApiUrl) else {\n            statePromise.set(.failed("Invalid release URL"))\n            return\n        }\n        var request = URLRequest(url: url)\n        request.timeoutInterval = 15\n        request.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")\n        request.setValue("Spectre-iOS", forHTTPHeaderField: "User-Agent")\n\n        let session = URLSession(configuration: .ephemeral)\n        session.dataTask(with: request) { data, response, error in\n            defer {\n                session.finishTasksAndInvalidate()\n            }\n            if let error {\n                Queue.mainQueue().async {\n                    statePromise.set(.failed(error.localizedDescription))\n                }\n                return\n            }\n            guard let http = response as? HTTPURLResponse, (200 ..< 300).contains(http.statusCode), let data else {\n                let code = (response as? HTTPURLResponse)?.statusCode ?? 0\n                Queue.mainQueue().async {\n                    statePromise.set(.failed("HTTP \\(code)"))\n                }\n                return\n            }\n            guard let json = (try? JSONSerialization.jsonObject(with: data, options: [])) as? [String: Any],\n                  let tagName = json["tag_name"] as? String,\n                  let assets = json["assets"] as? [[String: Any]] else {\n                Queue.mainQueue().async {\n                    statePromise.set(.failed("Unexpected GitHub response"))\n                }\n                return\n            }\n            var ipaUrl: URL?\n            var ipaSize: Int64 = 0\n            for asset in assets {\n                if let name = asset["name"] as? String,\n                   name.lowercased().hasSuffix(".ipa"),\n                   let dl = asset["browser_download_url"] as? String,\n                   let parsed = URL(string: dl) {\n                    ipaUrl = parsed\n                    ipaSize = (asset["size"] as? NSNumber)?.int64Value ?? 0\n                    break\n                }\n            }\n            guard let resolvedIpaUrl = ipaUrl else {\n                Queue.mainQueue().async {\n                    statePromise.set(.failed("IPA asset not found in release"))\n                }\n                return\n            }\n            let displayName = (json["name"] as? String).flatMap({ $0.isEmpty ? nil : $0 }) ?? tagName\n            let rawNotes = ((json["body"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)\n            let clippedNotes = rawNotes.count > 420 ? String(rawNotes.prefix(420)) + "…" : rawNotes\n            let parsedBuild = ggExtractBuildNumber(from: tagName) != 0 ? ggExtractBuildNumber(from: tagName) : ggExtractBuildNumber(from: displayName)\n            let info = GGClientReleaseInfo(\n                tagName: tagName,\n                displayName: displayName,\n                buildNumber: parsedBuild,\n                ipaUrl: resolvedIpaUrl,\n                ipaSizeBytes: ipaSize,\n                releaseNotes: clippedNotes\n            )\n            Queue.mainQueue().async {\n                statePromise.set(.loaded(info))\n            }\n        }.resume()\n    }\n\n    let downloadIpa: (GGClientReleaseInfo) -> Void = { info in\n        activeDownloader?.cancel()\n        statePromise.set(.downloading(info: info, progress: 0.0, writtenBytes: 0, totalBytes: info.ipaSizeBytes))\n        let downloader = GGIpaDownloadController(\n            onProgress: { ratio, written, total in\n                let effectiveTotal = total > 0 ? total : info.ipaSizeBytes\n                statePromise.set(.downloading(info: info, progress: ratio, writtenBytes: written, totalBytes: effectiveTotal))\n            },\n            onComplete: { result in\n                activeDownloader = nil\n                switch result {\n                case let .success(fileURL):\n                    statePromise.set(.loaded(info))\n                    let activity = UIActivityViewController(activityItems: [fileURL], applicationActivities: nil)\n                    if let vc = controllerRef {\n                        if let popover = activity.popoverPresentationController {\n                            popover.sourceView = vc.view\n                            popover.sourceRect = CGRect(x: vc.view.bounds.midX, y: vc.view.bounds.midY, width: 1, height: 1)\n                        }\n                        vc.present(activity, animated: true, completion: nil)\n                    } else {\n                        menuContext.presentNative(activity)\n                    }\n                case let .failure(error):\n                    statePromise.set(.failed(error.localizedDescription))\n                }\n            }\n        )\n        activeDownloader = downloader\n        downloader.start(url: info.ipaUrl)\n    }\n\n    let cancelDownload: () -> Void = {\n        activeDownloader?.cancel()\n        activeDownloader = nil\n        checkLatestRelease()\n    }\n\n    let copyRepoUrl: () -> Void = {\n        UIPasteboard.general.string = ggRepoJsonUrl\n        let isRu = GGLocalization.shared.languageCode == "ru"\n        menuContext.presentToast(isRu ? "Ссылка на repo.json скопирована" : "repo.json URL copied")\n    }\n\n    let arguments = GGClientUpdateArguments(\n        checkNow: checkLatestRelease,\n        downloadIpa: downloadIpa,\n        cancelDownload: cancelDownload,\n        copyRepoUrl: copyRepoUrl\n    )\n\n    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, statePromise.get(), GGLocalization.shared.languageCodeSignal)\n    |> map { presentationData, state, _ -> (ItemListControllerState, (ItemListNodeState, Any)) in\n        let isRu = GGLocalization.shared.languageCode == "ru"\n        var entries: [GGClientUpdateEntry] = []\n\n        entries.append(.statusHeader(isRu ? "Версия" : "Version"))\n        entries.append(.currentVersion(\n            title: isRu ? "Установлена" : "Installed",\n            value: "\\(localShortVersion) (b\\(localBuildString))"\n        ))\n\n        switch state {\n        case .idle, .checking:\n            entries.append(.latestVersion(\n                title: isRu ? "Последняя сборка" : "Latest Build",\n                value: isRu ? "Проверка…" : "Checking…"\n            ))\n        case let .loaded(info):\n            let hasNewer = info.buildNumber > localBuildInt && localBuildInt > 0\n            let sizeStr = info.ipaSizeBytes > 0 ? " · \\(ggFormatMegabytes(info.ipaSizeBytes))" : ""\n            let statusLabel: String\n            if hasNewer {\n                statusLabel = isRu ? "Доступна b\\(info.buildNumber)\\(sizeStr)" : "Available b\\(info.buildNumber)\\(sizeStr)"\n            } else if info.buildNumber > 0 {\n                statusLabel = isRu ? "Актуальна (b\\(info.buildNumber))\\(sizeStr)" : "Up to date (b\\(info.buildNumber))\\(sizeStr)"\n            } else {\n                statusLabel = "\\(info.displayName)\\(sizeStr)"\n            }\n            entries.append(.latestVersion(\n                title: isRu ? "Последняя сборка" : "Latest Build",\n                value: statusLabel\n            ))\n            if !info.releaseNotes.isEmpty {\n                entries.append(.releaseNotes(info.releaseNotes))\n            }\n        case let .downloading(info, progress, written, total):\n            let pct = Int((progress * 100.0).rounded())\n            let detail = total > 0\n                ? "\\(pct)% (\\(ggFormatMegabytes(written)) / \\(ggFormatMegabytes(total)))"\n                : "\\(ggFormatMegabytes(written))"\n            entries.append(.latestVersion(\n                title: info.buildNumber > 0 ? "b\\(info.buildNumber)" : info.displayName,\n                value: detail\n            ))\n        case let .failed(message):\n            entries.append(.latestVersion(\n                title: isRu ? "Последняя сборка" : "Latest Build",\n                value: isRu ? "Ошибка" : "Error"\n            ))\n            entries.append(.releaseNotes(message))\n        }\n\n        entries.append(.actionsHeader(isRu ? "Установка поверх" : "In-Place Update"))\n        switch state {\n        case let .loaded(info):\n            let hasNewer = info.buildNumber > localBuildInt && localBuildInt > 0\n            let buttonTitle = hasNewer\n                ? (isRu ? "Скачать b\\(info.buildNumber) и открыть в iApps Store" : "Download b\\(info.buildNumber) & Open in iApps Store")\n                : (isRu ? "Скачать IPA (b\\(info.buildNumber)) и открыть в iApps Store" : "Download IPA (b\\(info.buildNumber)) & Open in iApps Store")\n            entries.append(.downloadAction(title: buttonTitle, info: info))\n            entries.append(.checkAction(isRu ? "Проверить снова" : "Check Again"))\n        case .downloading:\n            entries.append(.cancelDownloadAction(isRu ? "Отменить загрузку" : "Cancel Download"))\n        case .idle, .checking, .failed:\n            entries.append(.checkAction(isRu ? "Проверить обновление" : "Check for Updates"))\n        }\n\n        entries.append(.repoHeader(isRu ? "Источник для iApps Store" : "iApps Store Source"))\n        entries.append(.copyRepoAction(isRu ? "Скопировать ссылку на repo.json" : "Copy repo.json Source URL"))\n        entries.append(.repoFooter(\n            isRu\n                ? "В фоне проверки не выполняются (0% расхода батареи). Устанавливайте новую сборку поверх текущего приложения с тем же Bundle ID (\\(localBundleId)) — удалять клиент не нужно, все чаты, аккаунты и настройки сохранятся."\n                : "Checks run only manually (0% background battery impact). Install the downloaded IPA over the existing app using the same Bundle ID (\\(localBundleId)) — no reinstall needed."\n        ))\n\n        let title = isRu ? "Обновление клиента" : "App Updates"\n        let controllerState = ItemListControllerState(\n            presentationData: ItemListPresentationData(presentationData),\n            title: .text(title),\n            leftNavigationButton: nil,\n            rightNavigationButton: nil,\n            backNavigationButton: ItemListBackButton(title: presentationData.strings.Common_Back),\n            animateChanges: false\n        )\n        let listState = ItemListNodeState(\n            presentationData: ItemListPresentationData(presentationData),\n            entries: entries,\n            style: .blocks,\n            animateChanges: false\n        )\n        return (controllerState, (listState, arguments))\n    }\n\n    let controller = ItemListController(context: context, state: signal)\n    controllerRef = controller\n    var hasCheckedOnce = false\n    controller.didAppear = { _ in\n        if !hasCheckedOnce {\n            hasCheckedOnce = true\n            checkLatestRelease()\n        }\n    }\n    controller.didDisappear = { _ in\n        if controllerRef?.navigationController == nil {\n            activeDownloader?.cancel()\n            activeDownloader = nil\n        }\n    }\n    return controller\n}\n'
with open("Ghostgram/GGSettingsUI/Sources/Screens/GGSettingsDataScreens.swift", "w", encoding="utf-8") as f:
    f.write(gg_data_screens_swift)
print("Synced Ghostgram/GGSettingsUI/Sources/Screens/GGSettingsDataScreens.swift.")
# 7) Chat auto-scroll & keyboard behavior fix (CoreList)
replace_once(
    "submodules/TelegramUI/Sources/PreparedChatHistoryViewTransition.swift",
    """        case .positionRestoration:
            hold = .always
            scrollKind = .positionRestoration""",
    """        case .positionRestoration:
            // SPECTRE: yield to newest edge (like .unread) so reopening a chat at/near the bottom
            // never traps incoming messages behind the input bar or opens a gap on keyboard dismiss.
            hold = .yieldingToNewestEdge
            scrollKind = .positionRestoration""",
    "positionRestoration yields to newest edge",
)
replace_once(
    "submodules/TelegramUI/Components/CoreList/CoreListDemo/CoreVirtualListView.swift",
    """            let pinsLoadedTop = !resolvedAnchor.preservesVisibleContent
                && !resolvedAnchor.isPin
                && !resolvedAnchor.isHeld
                && anchorFarEdgeOldHeight == nil
                && !hasScrollTo
                && !hasAdditionalScrollDistance
                && oldWindow.startIndex == 0
                && oldEdges.min.map { abs(oldSettledOffset - $0) <= 1e-6 } == true""",
    """            let pinsLoadedTop = !resolvedAnchor.preservesVisibleContent
                && !resolvedAnchor.isPin
                && !resolvedAnchor.isHeld
                && anchorFarEdgeOldHeight == nil
                && !hasScrollTo
                && !hasAdditionalScrollDistance
                && oldWindow.startIndex == 0
                && oldEdges.min.map { abs(oldSettledOffset - $0) <= 2.0 } == true""",
    "relax pinsLoadedTop tolerance in CoreVirtualListView",
)
replace_once(
    "submodules/TelegramUI/Components/CoreList/CoreListDemo/CoreVirtualListView.swift",
    """            if newWindow.startIndex == 0,
               let minimum = naturalEdges.min,
               abs(newSettledOffset - minimum) <= 1e-6 {""",
    """            if newWindow.startIndex == 0,
               let minimum = naturalEdges.min,
               abs(newSettledOffset - minimum) <= 2.0 {""",
    "relax clamped-newest-edge landing tolerance in CoreVirtualListView",
)
replace_once(
    "submodules/TelegramUI/Components/CoreList/CoreListDemo/CoreVirtualListView.swift",
    """        if oldWindow.startIndex == 0,
           let minimum = oldEdges.min,
           abs(oldSettledOffset - minimum) <= 1e-6 {""",
    """        if oldWindow.startIndex == 0,
           let minimum = oldEdges.min,
           abs(oldSettledOffset - minimum) <= 2.0 {""",
    "relax resolveAnchor newest-edge tolerance in CoreVirtualListView",
)
replace_once(
    "submodules/TelegramUI/Components/Chat/ChatHistoryListViewBackend/Sources/CoreListChatHistoryBackend.swift",
    """        var sizeChanged = false
        let previousSideInsets = (left: self.currentInsets.left, right: self.currentInsets.right)""",
    """        // SPECTRE: capture pre-pass bottom state and top inset before entries/insets mutate so
        // arrivals at index 0 and keyboard transitions keep the newest message above the input bar.
        let preVisibleOffset = self.visibleContentOffset(.settled)
        let previousTopInset = self.currentInsets.top
        let wasHoldingStrict = self.coreList.isHoldingScrollTarget && (self.coreList.heldScrollTargetYieldsToNewestEdge == false)

        var sizeChanged = false
        let previousSideInsets = (left: self.currentInsets.left, right: self.currentInsets.right)""",
    "capture pre-pass scroll offset & top inset in CoreListChatHistoryBackend",
)
replace_once(
    "submodules/TelegramUI/Components/Chat/ChatHistoryListViewBackend/Sources/CoreListChatHistoryBackend.swift",
    """        // Not under the finger, nor during momentum: there a target ends the fling (its settled frames are the
        // flight's destination, so the rest of it jumps there), and the list's own placement keeps the screen-bottom
        // side of the row instead.
        if scrollTo == nil, !self.isTracking, !self.coreList.isScrollDecelerating, let resize = updatedRowIndices.first(where: { $0.resizeAnchor != nil }), let anchor = resize.resizeAnchor {
            scrollTo = self.keepingEdge(of: resize.index, anchor: anchor)
        }""",
    """        // Not under the finger, nor during momentum: there a target ends the fling (its settled frames are the
        // flight's destination, so the rest of it jumps there), and the list's own placement keeps the screen-bottom
        // side of the row instead.
        if scrollTo == nil, !self.isTracking, !self.coreList.isScrollDecelerating, let resize = updatedRowIndices.first(where: { $0.resizeAnchor != nil }), let anchor = resize.resizeAnchor {
            scrollTo = self.keepingEdge(of: resize.index, anchor: anchor)
        }

        // SPECTRE: keep the rotated chat auto-scrolled to the newest edge when the user is already
        // at/near the bottom (within the 40pt down-arrow threshold) and new messages arrive at
        // index 0, or when the keyboard opens/closes over a bottom-anchored chat. Never interrupts
        // manual scrolling, flings, scrolled-up reading, or streaming pinned bot replies.
        if scrollTo == nil,
           self.rotated,
           !self.entries.isEmpty,
           !self.isTracking,
           !self.coreList.isScrollDecelerating,
           !self.coreList.holdsPinnedRowAtBottomEdge,
           self.overscrollHoldDistance == 0.0,
           case let .known(settledOffset) = preVisibleOffset {
            let newestIsAd = (self.entries[0].listItem as? ChatMessageItem).map { EngineMessage($0.message).adAttribute != nil } ?? false
            let insertedAtNewestEdge = !newestIsAd
                && !insertIndicesAndItems.isEmpty
                && insertIndicesAndItems.count < self.entries.count
                && insertIndicesAndItems.contains(where: { $0.index == 0 })
            let keyboardOpened = !newestIsAd && sizeChanged && (self.currentInsets.top - previousTopInset) > 40.0
            let keyboardClosedWithGap = !newestIsAd && sizeChanged && (previousTopInset - self.currentInsets.top) > 40.0 && settledOffset < -1.0
            let nearBottom = settledOffset <= 40.0 && (!wasHoldingStrict || settledOffset <= 2.0)

            if (insertedAtNewestEdge && nearBottom) || (keyboardOpened && settledOffset <= 40.0) || keyboardClosedWithGap {
                scrollTo = CoreListScrollTarget(index: 0, direction: .backward, hold: nil, pinsRow: false) { _, _ in
                    return 0.0
                }
            }
        }""",
    "auto-scroll newest edge arrivals and keyboard open/close in CoreListChatHistoryBackend",
)

# 8) Spectre full rebrand & 5 selectable app icons
replace_once(
    "Ghostgram/Features/Interface/BUILD",
    """filegroup(
    name = "GhostAppIcon",
    srcs = glob(["Assets/AppIcons/Ghost.alticon/*.png"]),
    visibility = ["//visibility:public"],
)""",
    """filegroup(
    name = "GhostAppIcon",
    srcs = glob(["Assets/AppIcons/Ghost.alticon/*.png"]),
    visibility = ["//visibility:public"],
)

filegroup(
    name = "SpectreAMOLEDAppIcon",
    srcs = glob(["Assets/AppIcons/SpectreAMOLED.alticon/*.png"]),
    visibility = ["//visibility:public"],
)

filegroup(
    name = "SpectreNeonAppIcon",
    srcs = glob(["Assets/AppIcons/SpectreNeon.alticon/*.png"]),
    visibility = ["//visibility:public"],
)

filegroup(
    name = "SpectreGlassAppIcon",
    srcs = glob(["Assets/AppIcons/SpectreGlass.alticon/*.png"]),
    visibility = ["//visibility:public"],
)

filegroup(
    name = "SpectreChromeAppIcon",
    srcs = glob(["Assets/AppIcons/SpectreChrome.alticon/*.png"]),
    visibility = ["//visibility:public"],
)""",
    "register 4 additional Spectre alticon filegroups in GGInterface BUILD",
)
replace_once(
    "Telegram/Telegram-iOS/AlternateIcons.plist",
    """    <!-- GHOST: Ghostgram app icon (W2-5; the duck removed by the owner, 2026-10-28) -->
    <key>Ghost</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>GhostgramIcon</string>
            <string>GhostgramNotificationIcon</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
</dict>""",
    """    <!-- GHOST: Spectre primary & alternate app icons -->
    <key>Ghost</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>GhostgramIcon</string>
            <string>GhostgramNotificationIcon</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
    <key>SpectreAMOLED</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>SpectreAMOLEDIcon</string>
            <string>SpectreAMOLEDNotificationIcon</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
    <key>SpectreNeon</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>SpectreNeonIcon</string>
            <string>SpectreNeonNotificationIcon</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
    <key>SpectreGlass</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>SpectreGlassIcon</string>
            <string>SpectreGlassNotificationIcon</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
    <key>SpectreChrome</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>SpectreChromeIcon</string>
            <string>SpectreChromeNotificationIcon</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
</dict>""",
    "add Spectre alternate icons to AlternateIcons.plist",
)
replace_once(
    "Telegram/Telegram-iOS/AlternateIcons-iPad.plist",
    """    <!-- GHOST: Ghostgram app icon (W2-5; the duck removed by the owner, 2026-10-28) -->
    <key>Ghost</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>GhostgramIconIpad</string>
            <string>GhostgramIconLargeIpad</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
</dict>""",
    """    <!-- GHOST: Spectre primary & alternate app icons -->
    <key>Ghost</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>GhostgramIconIpad</string>
            <string>GhostgramIconLargeIpad</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
    <key>SpectreAMOLED</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>SpectreAMOLEDIconIpad</string>
            <string>SpectreAMOLEDIconLargeIpad</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
    <key>SpectreNeon</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>SpectreNeonIconIpad</string>
            <string>SpectreNeonIconLargeIpad</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
    <key>SpectreGlass</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>SpectreGlassIconIpad</string>
            <string>SpectreGlassIconLargeIpad</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
    <key>SpectreChrome</key>
    <dict>
        <key>CFBundleIconFiles</key>
        <array>
            <string>SpectreChromeIconIpad</string>
            <string>SpectreChromeIconLargeIpad</string>
        </array>
        <key>UIPrerenderedIcon</key>
        <true/>
    </dict>
</dict>""",
    "add Spectre alternate icons to AlternateIcons-iPad.plist",
)
replace_once(
    "Telegram/BUILD",
    """    <key>CFBundleDisplayName</key>
    <string>Ghostgram</string> <!-- GHOST: app name -->
    <key>CFBundleIdentifier</key>
    <string>{telegram_bundle_id}</string>
    <key>CFBundleName</key>
    <string>Ghostgram</string> <!-- GHOST: app name -->""",
    """    <key>CFBundleDisplayName</key>
    <string>Spectre</string> <!-- SPECTRE: app name -->
    <key>CFBundleIdentifier</key>
    <string>{telegram_bundle_id}</string>
    <key>CFBundleName</key>
    <string>Spectre</string> <!-- SPECTRE: app name -->""",
    "set CFBundleDisplayName/CFBundleName to Spectre in Telegram/BUILD",
)
replace_once(
    "Telegram/BUILD",
    """    <key>NSLocationAlwaysUsageDescription</key>
    <string>When you send your location to your friends, Ghostgram needs access to show them a map. You also need this to send locations from an Apple Watch.</string> <!-- GHOST: app name -->
    <key>NSLocationWhenInUseUsageDescription</key>
    <string>When you send your location to your friends, Ghostgram needs access to show them a map.</string> <!-- GHOST: app name -->
    <key>NSMicrophoneUsageDescription</key>
    <string>We need this so that you can record and share voice messages and videos with sound.</string>
    <key>NSMotionUsageDescription</key>
    <string>When you send your location to your friends, Ghostgram needs access to show them a map.</string> <!-- GHOST: app name -->""",
    """    <key>NSLocationAlwaysUsageDescription</key>
    <string>When you send your location to your friends, Spectre needs access to show them a map. You also need this to send locations from an Apple Watch.</string> <!-- SPECTRE: app name -->
    <key>NSLocationWhenInUseUsageDescription</key>
    <string>When you send your location to your friends, Spectre needs access to show them a map.</string> <!-- SPECTRE: app name -->
    <key>NSMicrophoneUsageDescription</key>
    <string>We need this so that you can record and share voice messages and videos with sound.</string>
    <key>NSMotionUsageDescription</key>
    <string>When you send your location to your friends, Spectre needs access to show them a map.</string> <!-- SPECTRE: app name -->""",
    "rebrand location permission descriptions to Spectre in Telegram/BUILD",
)
replace_once(
    "Telegram/BUILD",
    """    alternate_icons = [
        # GHOST: Ghostgram's app icon (Ghost — W2-5; the duck removed by the owner, 2026-10-28); the identifier is the `.alticon` folder name
        "//Ghostgram/Features/Interface:GhostAppIcon",
    ],""",
    """    alternate_icons = [
        # SPECTRE: primary & 4 selectable alternate app icons
        "//Ghostgram/Features/Interface:GhostAppIcon",
        "//Ghostgram/Features/Interface:SpectreAMOLEDAppIcon",
        "//Ghostgram/Features/Interface:SpectreNeonAppIcon",
        "//Ghostgram/Features/Interface:SpectreGlassAppIcon",
        "//Ghostgram/Features/Interface:SpectreChromeAppIcon",
    ],""",
    "bundle all 5 Spectre alternate icons in Telegram/BUILD",
)
replace_once(
    "submodules/TelegramUI/Sources/AppDelegate.swift",
    """        }, getAvailableAlternateIcons: {
            if #available(iOS 10.3, *) {
                // GHOST: client branding — only Ghostgram's ghost; Telegram's icons and the duck are not shipped (owner, 2026-10-27, 2026-10-28)
                let icons = [PresentationAppIcon(name: "Ghost", imageName: "GhostgramIcon@3x", isDefault: true)]
                return icons
            } else {
                return []
            }""",
    """        }, getAvailableAlternateIcons: {
            if #available(iOS 10.3, *) {
                // SPECTRE: 5 selectable branded app icons (all unlocked without Premium)
                let icons = [
                    PresentationAppIcon(name: "Ghost", imageName: "GhostgramIcon@3x", isDefault: true, isPremium: false),
                    PresentationAppIcon(name: "SpectreAMOLED", imageName: "SpectreAMOLEDIcon@3x", isDefault: false, isPremium: false),
                    PresentationAppIcon(name: "SpectreNeon", imageName: "SpectreNeonIcon@3x", isDefault: false, isPremium: false),
                    PresentationAppIcon(name: "SpectreGlass", imageName: "SpectreGlassIcon@3x", isDefault: false, isPremium: false),
                    PresentationAppIcon(name: "SpectreChrome", imageName: "SpectreChromeIcon@3x", isDefault: false, isPremium: false),
                ]
                return icons
            } else {
                return []
            }""",
    "expose all 5 Spectre app icons in AppDelegate",
)
replace_once(
    "submodules/SettingsUI/Sources/Themes/ThemeSettingsAppIconItem.swift",
    """                                case "Ghost": // GHOST: Ghostgram's app icon (W2-5)
                                    name = GGStrings.Interface.Menu.ghostIconName""",
    """                                case "Ghost": // SPECTRE: primary & selectable app icons
                                    name = GGStrings.Interface.Menu.ghostIconName
                                case "SpectreAMOLED":
                                    name = "AMOLED"
                                case "SpectreNeon":
                                    name = "Neon"
                                case "SpectreGlass":
                                    name = "Glass"
                                case "SpectreChrome":
                                    name = "Chrome\"""",
    "name all 5 Spectre app icons in ThemeSettingsAppIconItem",
)
replace_once(
    "Ghostgram/GGSettingsUI/Sources/Screens/GGMenuScreen.swift",
    """/// The project's public chats: shown on the root and in «О приложении».
let ggMenuLinks: [(id: String, url: String, username: String, icon: GGMenuIcon)] = [
    (id: "channel", url: "https://t.me/ghostgrama", username: "@ghostgrama", icon: .bundle("Chat/Context Menu/Channels")),
    (id: "chat", url: "https://t.me/ghostgramchat", username: "@ghostgramchat", icon: .bundle("Chat/Context Menu/Groups")),
    (id: "forum", url: "https://t.me/ghostgramforum", username: "@ghostgramforum", icon: .bundle("Chat/Context Menu/Replies"))
]""",
    """/// Public links: cleared for private Spectre build (no third-party Ghostgram channels/chats).
let ggMenuLinks: [(id: String, url: String, username: String, icon: GGMenuIcon)] = []""",
    "remove upstream Ghostgram Telegram links from GGMenuScreen",
)
replace_once(
    "Ghostgram/GGSettingsUI/Sources/Screens/GGMenuScreen.swift",
    """    result.entries.append(GGMenuEntry(id: .sectionHeader("root.links"), key: GGMenuSortKey(section: 4, rank: 0, order: 0, tie: ""), section: 4, payload: .sectionHeader(GGStrings.Menu.Root.links), menuContext: menuContext))
    for (index, link) in ggMenuLinks.enumerated() {
        result.entries.append(GGMenuEntry(id: .link(link.id), key: GGMenuSortKey(section: 4, rank: 1, order: index, tie: ""), section: 4, payload: .navigation(title: ggMenuLinkTitle(link.id), subtitle: nil, label: link.username, icon: link.icon, enabled: true, destructive: false), menuContext: menuContext))
    }
    result.entries.append(GGMenuEntry(id: .sectionFooter("root.links"), key: GGMenuSortKey(section: 4, rank: 2, order: 0, tie: ""), section: 4, payload: .footer(GGStrings.Menu.Root.footer(version: ggAppVersionString())), menuContext: menuContext))""",
    """    if !ggMenuLinks.isEmpty {
        result.entries.append(GGMenuEntry(id: .sectionHeader("root.links"), key: GGMenuSortKey(section: 4, rank: 0, order: 0, tie: ""), section: 4, payload: .sectionHeader(GGStrings.Menu.Root.links), menuContext: menuContext))
        for (index, link) in ggMenuLinks.enumerated() {
            result.entries.append(GGMenuEntry(id: .link(link.id), key: GGMenuSortKey(section: 4, rank: 1, order: index, tie: ""), section: 4, payload: .navigation(title: ggMenuLinkTitle(link.id), subtitle: nil, label: link.username, icon: link.icon, enabled: true, destructive: false), menuContext: menuContext))
        }
    }
    result.entries.append(GGMenuEntry(id: .sectionFooter("root.links"), key: GGMenuSortKey(section: 4, rank: 2, order: 0, tie: ""), section: 4, payload: .footer(GGStrings.Menu.Root.footer(version: ggAppVersionString())), menuContext: menuContext))""",
    "hide empty links section header in GGMenuScreen",
)
replace_once(
    "Ghostgram/Features/ProfileExport/Sources/GGProfileExportModule.swift",
    """        // Nick badge: slots, the network side (off until the user turns badges on), menu.
        GGNickBadgeSlots.register()
        GGNickBadgeMenu.register()
        GGNickBadgeService.shared.start()""",
    """        // SPECTRE: third-party GCONNECT nick badges / badges.gconnect.cc disabled in private build.""",
    "disable GCONNECT nick badge registration in GGProfileExportModule",
)

import glob as _gg_glob
import subprocess as _gg_subprocess
import sys as _gg_sys

_strings_updated = 0
for _sp in sorted(_gg_glob.glob("Ghostgram/Strings/*/*.json")):
    with open(_sp, "r", encoding="utf-8") as _sf:
        _sc = _sf.read()
    _new_sc = _sc.replace("Ghostgram", "Spectre")
    if _new_sc != _sc:
        with open(_sp, "w", encoding="utf-8") as _sf:
            _sf.write(_new_sc)
        _strings_updated += 1
if _strings_updated:
    print(f"Rebranded {_strings_updated} Ghostgram/Strings JSON files to Spectre")
_gg_subprocess.run([_gg_sys.executable, "Ghostgram/Strings/generate.py"], check=True)
if os.path.exists(".github/scripts/build-spectre-assets.py"):
    _gg_subprocess.run([_gg_sys.executable, ".github/scripts/build-spectre-assets.py"], check=True)
