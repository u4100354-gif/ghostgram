import os
import subprocess
import sys


def replace_once(path, old, new, label):
    with open(path, "r", encoding="utf-8") as f:
        s = f.read()
    if new in s:
        print(f"Already patched {path} ({label}).")
        return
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

# 3) Write full-featured GGSideloadNotifications.swift into submodules/TelegramUI/Sources/
gg_notif_swift = r"""import Foundation
import UIKit
import Intents
import UserNotifications
import SwiftSignalKit
import Postbox
import TelegramCore
import TelegramUIPreferences
import AccountContext
import AppLock
import GGFeaturesShared

final class GGSideloadBackgroundNotifier: @unchecked Sendable {
    private struct DeliveredItem: Sendable {
        let identifier: String
        let peerIdValue: Int64
        let namespace: Int32
        let id: Int32
    }

    private final class AccountSubscription {
        let account: Account
        let messagesDisposable: Disposable
        let reactionsDisposable: Disposable
        let badgeDisposable: Disposable
        let nameDisposable: Disposable
        let readMessagesDisposable: Disposable
        let watchedReadStatesDisposable = MetaDisposable()
        var watchedPeers: Set<PeerId> = []
        var unreadCount: Int32 = 0
        var displayName: String = ""

        init(
            account: Account,
            messagesDisposable: Disposable,
            reactionsDisposable: Disposable,
            badgeDisposable: Disposable,
            nameDisposable: Disposable,
            readMessagesDisposable: Disposable
        ) {
            self.account = account
            self.messagesDisposable = messagesDisposable
            self.reactionsDisposable = reactionsDisposable
            self.badgeDisposable = badgeDisposable
            self.nameDisposable = nameDisposable
            self.readMessagesDisposable = readMessagesDisposable
        }

        func dispose() {
            self.messagesDisposable.dispose()
            self.reactionsDisposable.dispose()
            self.badgeDisposable.dispose()
            self.nameDisposable.dispose()
            self.readMessagesDisposable.dispose()
            self.watchedReadStatesDisposable.dispose()
        }
    }

    private weak var sharedContext: SharedAccountContextImpl?
    private let accountsDisposable = MetaDisposable()
    private let lockStateDisposable = MetaDisposable()
    private let pendingFetchDisposables = DisposableSet()
    private let reconcileDisposables = DisposableSet()
    private var reconcileTimer: SwiftSignalKit.Timer?

    private var subscriptions: [AccountRecordId: AccountSubscription] = [:]
    private var isAppLocked: Bool = false
    private var avatarCache: [PeerId: Data] = [:]
    private var lastSoundTimeByPeer: [PeerId: CFAbsoluteTime] = [:]

    init(sharedContext: SharedAccountContextImpl, appLockContext: AppLockContextImpl) {
        self.sharedContext = sharedContext

        guard getenv("GG_SIDELOAD_FALLBACK") != nil else {
            return
        }

        self.lockStateDisposable.set((appLockContext.isPasscodeLocked
        |> deliverOnMainQueue).start(next: { [weak self] locked in
            self?.isAppLocked = locked
        }))

        self.accountsDisposable.set((sharedContext.activeAccountContexts
        |> deliverOnMainQueue).start(next: { [weak self] _, accounts, _ in
            guard let self else {
                return
            }
            let activeIds = Set(accounts.map { $0.0 })
            for existingId in Array(self.subscriptions.keys) where !activeIds.contains(existingId) {
                self.subscriptions[existingId]?.dispose()
                self.subscriptions.removeValue(forKey: existingId)
            }
            for (recordId, accountContext, _) in accounts where self.subscriptions[recordId] == nil {
                self.subscribe(recordId: recordId, account: accountContext.account)
            }
        }))
    }

    deinit {
        self.reconcileTimer?.invalidate()
        self.accountsDisposable.dispose()
        self.lockStateDisposable.dispose()
        self.pendingFetchDisposables.dispose()
        self.reconcileDisposables.dispose()
        for sub in self.subscriptions.values {
            sub.dispose()
        }
    }

    private func subscribe(recordId: AccountRecordId, account: Account) {
        let engine = TelegramEngine(account: account)

        let messagesDisposable = (account.stateManager.notificationMessages
        |> deliverOnMainQueue).start(next: { [weak self] messageList in
            guard let self else {
                return
            }
            self.handleIncomingMessages(recordId: recordId, account: account, messageList: messageList)
        })

        let reactionsDisposable = (account.stateManager.reactionNotifications
        |> deliverOnMainQueue).start(next: { [weak self] reactions in
            guard let self else {
                return
            }
            self.handleIncomingReactions(recordId: recordId, account: account, reactions: reactions)
        })

        let badgeDisposable: Disposable
        if let sharedContext = self.sharedContext {
            badgeDisposable = (renderedTotalUnreadCount(accountManager: sharedContext.accountManager, engine: engine)
            |> deliverOnMainQueue).start(next: { [weak self] count, _ in
                guard let self else {
                    return
                }
                self.subscriptions[recordId]?.unreadCount = count
                self.syncAppIconBadge()
                self.scheduleReconcileDeliveredNotifications()
            })
        } else {
            badgeDisposable = EmptyDisposable
        }

        let nameDisposable = (engine.data.subscribe(TelegramEngine.EngineData.Item.Peer.Peer(id: account.peerId))
        |> deliverOnMainQueue).start(next: { [weak self] peer in
            guard let self, let peer else {
                return
            }
            self.subscriptions[recordId]?.displayName = peer.compactDisplayTitle
        })

        let readMessagesDisposable = (account.stateManager.appliedIncomingReadMessages
        |> deliverOnMainQueue).start(next: { [weak self] _ in
            self?.scheduleReconcileDeliveredNotifications()
        })

        self.subscriptions[recordId] = AccountSubscription(
            account: account,
            messagesDisposable: messagesDisposable,
            reactionsDisposable: reactionsDisposable,
            badgeDisposable: badgeDisposable,
            nameDisposable: nameDisposable,
            readMessagesDisposable: readMessagesDisposable
        )
        self.scheduleReconcileDeliveredNotifications()
    }

    private func trackNotifiedPeer(recordId: AccountRecordId, peerId: PeerId) {
        guard let sub = self.subscriptions[recordId] else {
            return
        }
        if sub.watchedPeers.insert(peerId).inserted {
            self.refreshWatchedReadStates(recordId: recordId)
        }
    }

    private func refreshWatchedReadStates(recordId: AccountRecordId) {
        guard let sub = self.subscriptions[recordId] else {
            return
        }
        if sub.watchedPeers.isEmpty {
            sub.watchedReadStatesDisposable.set(nil)
            return
        }
        let keys = sub.watchedPeers.map { PostboxViewKey.combinedReadState(peerId: $0, handleThreads: true) }
        sub.watchedReadStatesDisposable.set((sub.account.postbox.combinedView(keys: keys)
        |> deliverOnMainQueue).start(next: { [weak self] _ in
            self?.scheduleReconcileDeliveredNotifications()
        }))
    }

    private func scheduleReconcileDeliveredNotifications() {
        self.reconcileTimer?.invalidate()
        let timer = SwiftSignalKit.Timer(timeout: 0.25, repeat: false, completion: { [weak self] in
            self?.reconcileDeliveredNotifications()
        }, queue: Queue.mainQueue())
        self.reconcileTimer = timer
        timer.start()
    }

    private func reconcileDeliveredNotifications() {
        self.reconcileTimer = nil
        UNUserNotificationCenter.current().getDeliveredNotifications { [weak self] notifications in
            var itemsByAccount: [Int64: [DeliveredItem]] = [:]
            for n in notifications {
                let info = n.request.content.userInfo
                guard let peerIdNum = info["peerId"] as? NSNumber,
                      let nsNum = info["messageId.namespace"] as? NSNumber,
                      let idNum = info["messageId.id"] as? NSNumber else {
                    continue
                }
                let accountIdVal = (info["accountId"] as? NSNumber)?.int64Value ?? 0
                let item = DeliveredItem(
                    identifier: n.request.identifier,
                    peerIdValue: peerIdNum.int64Value,
                    namespace: nsNum.int32Value,
                    id: idNum.int32Value
                )
                itemsByAccount[accountIdVal, default: []].append(item)
            }
            Queue.mainQueue().async {
                guard let self else {
                    return
                }
                self.reconcileDeliveredItems(itemsByAccount: itemsByAccount)
            }
        }
    }

    private func reconcileDeliveredItems(itemsByAccount: [Int64: [DeliveredItem]]) {
        if itemsByAccount.isEmpty {
            for (recordId, sub) in self.subscriptions where !sub.watchedPeers.isEmpty {
                sub.watchedPeers.removeAll()
                self.refreshWatchedReadStates(recordId: recordId)
            }
            return
        }

        for (recordId, sub) in self.subscriptions {
            let matchingItems: [DeliveredItem]
            if let exact = itemsByAccount[sub.account.id.int64] {
                matchingItems = exact
            } else if self.subscriptions.count == 1, let fallback = itemsByAccount[0] {
                matchingItems = fallback
            } else {
                matchingItems = []
            }

            if matchingItems.isEmpty {
                if !sub.watchedPeers.isEmpty {
                    sub.watchedPeers.removeAll()
                    self.refreshWatchedReadStates(recordId: recordId)
                }
                continue
            }

            let disp = (sub.account.postbox.transaction { transaction -> ([String], Set<PeerId>) in
                var toRemove: [String] = []
                var remainingPeers = Set<PeerId>()
                for item in matchingItems {
                    let peerId = PeerId(item.peerIdValue)
                    let readState = transaction.getCombinedPeerReadState(peerId)
                    var isRead = false
                    if let readState {
                        if readState.count == 0 {
                            isRead = true
                        } else {
                            for (stateNs, state) in readState.states where stateNs == item.namespace {
                                switch state {
                                case let .idBased(maxIncomingReadId, _, _, _, _):
                                    if item.id <= maxIncomingReadId {
                                        isRead = true
                                    }
                                case let .indexBased(maxIncomingReadIndex, _, _, _):
                                    if item.id <= maxIncomingReadIndex.id.id {
                                        isRead = true
                                    }
                                }
                            }
                        }
                    } else {
                        isRead = true
                    }

                    if isRead {
                        toRemove.append(item.identifier)
                    } else {
                        remainingPeers.insert(peerId)
                    }
                }
                return (toRemove, remainingPeers)
            }
            |> deliverOnMainQueue).start(next: { [weak self] toRemove, remainingPeers in
                if !toRemove.isEmpty {
                    UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: toRemove)
                }
                guard let self, let currentSub = self.subscriptions[recordId] else {
                    return
                }
                if currentSub.watchedPeers != remainingPeers {
                    currentSub.watchedPeers = remainingPeers
                    self.refreshWatchedReadStates(recordId: recordId)
                }
            })
            self.reconcileDisposables.add(disp)
        }
    }

    private func totalUnreadBadgeCount() -> Int {
        var total: Int32 = 0
        for sub in self.subscriptions.values {
            total += max(0, sub.unreadCount)
        }
        return Int(total)
    }

    private func syncAppIconBadge() {
        let count = self.totalUnreadBadgeCount()
        if #available(iOS 16.0, *) {
            UNUserNotificationCenter.current().setBadgeCount(count, withCompletionHandler: nil)
        }
    }

    private func recipientAccountSuffix(for recordId: AccountRecordId) -> String {
        guard self.subscriptions.count > 1,
              let name = self.subscriptions[recordId]?.displayName,
              !name.isEmpty else {
            return ""
        }
        return " → \(name)"
    }

    private func shouldPlaySound(for peerId: PeerId) -> Bool {
        let now = CFAbsoluteTimeGetCurrent()
        if let last = self.lastSoundTimeByPeer[peerId], (now - last) < 3.0 {
            return false
        }
        self.lastSoundTimeByPeer[peerId] = now
        return true
    }

    private func handleIncomingMessages(
        recordId: AccountRecordId,
        account: Account,
        messageList: [([Message], PeerGroupId, Bool, MessageHistoryThreadData?)]
    ) {
        guard UIApplication.shared.applicationState != .active else {
            return
        }

        for (messages, _, notify, threadData) in messageList {
            guard notify,
                  let message = messages.first,
                  let peer = message.peers[message.id.peerId] else {
                continue
            }

            if GGNotificationFilter.inAppDecision(message: message, accountId: account.id) == .disabled {
                continue
            }

            let isMuted = message.attributes.contains(where: { attribute in
                if let attr = attribute as? NotificationInfoMessageAttribute {
                    return attr.flags.contains(.muted)
                }
                return false
            })
            if isMuted {
                continue
            }

            if message.id.peerId == account.peerId && !message.flags.contains(.WasScheduled) {
                continue
            }
            if let forwardInfo = message.forwardInfo, forwardInfo.flags.contains(.isImported) {
                continue
            }
            var skipAction = false
            for media in message.media {
                if let action = media as? TelegramMediaAction {
                    if case .messageAutoremoveTimeoutUpdated = action.action {
                        skipAction = true
                    } else if case .conferenceCall = action.action {
                        skipAction = true
                    }
                }
            }
            if skipAction {
                continue
            }

            let isSilentMode = GGNotificationFilter.inAppDecision(message: message, accountId: account.id) == .silent
            let hideContent = self.isAppLocked || GGContentPrivacyHooks.hidesContent(accountId: account.id, peerId: message.id.peerId)
            let identifier = "m\(message.id.peerId.toInt64()):\(message.id.namespace):\(message.id.id)"

            var userInfo: [AnyHashable: Any] = [
                "peerId": message.id.peerId.toInt64(),
                "accountId": account.id.int64,
                "messageId.namespace": message.id.namespace,
                "messageId.id": message.id.id
            ]
            if let _ = threadData, let threadId = message.threadId {
                userInfo["threadId"] = threadId
            }

            let categoryId = self.categoryIdentifier(for: peer)
            let playSound = !isSilentMode && self.shouldPlaySound(for: message.id.peerId)
            let badgeCount = max(1, self.totalUnreadBadgeCount())

            if hideContent {
                let content = UNMutableNotificationContent()
                content.title = "Ghostgram" + self.recipientAccountSuffix(for: recordId)
                content.body = "Новое сообщение"
                content.sound = playSound ? .default : nil
                content.badge = NSNumber(value: badgeCount)
                content.threadIdentifier = "\(message.id.peerId.toInt64())"
                content.categoryIdentifier = "unknown"
                content.userInfo = userInfo
                let req = UNNotificationRequest(identifier: identifier, content: content, trigger: nil)
                UNUserNotificationCenter.current().add(req, withCompletionHandler: nil)
                self.trackNotifiedPeer(recordId: recordId, peerId: message.id.peerId)
                continue
            }

            var baseTitle = EnginePeer(peer).compactDisplayTitle
            if baseTitle.isEmpty {
                baseTitle = "Ghostgram"
            }
            if let threadTitle = threadData?.info.title, !threadTitle.isEmpty {
                baseTitle = "\(baseTitle) · \(threadTitle)"
            }
            let displayTitle = baseTitle + self.recipientAccountSuffix(for: recordId)

            var subtitle = ""
            if let author = message.author, author.id != peer.id {
                subtitle = EnginePeer(author).compactDisplayTitle
            }

            let bodyText = self.formatMessageBody(message)
            let photoMedia = message.media.first(where: { $0 is TelegramMediaImage }) as? TelegramMediaImage

            self.resolveAvatarPngData(account: account, peer: peer) { [weak self] avatarData in
                guard let self else {
                    return
                }
                let deliver: (UNNotificationAttachment?) -> Void = { attachment in
                    let content = UNMutableNotificationContent()
                    content.title = displayTitle
                    if !subtitle.isEmpty {
                        content.subtitle = subtitle
                    }
                    content.body = bodyText
                    content.sound = playSound ? .default : nil
                    content.badge = NSNumber(value: badgeCount)
                    content.threadIdentifier = "\(message.id.peerId.toInt64())"
                    content.categoryIdentifier = categoryId
                    content.userInfo = userInfo
                    if let attachment {
                        content.attachments = [attachment]
                    }

                    let finalContent = self.applyCommunicationIntent(
                        content: content,
                        peerId: message.id.peerId,
                        donatedName: baseTitle,
                        displayedName: displayTitle,
                        body: bodyText,
                        avatarPngData: avatarData
                    )
                    let req = UNNotificationRequest(identifier: identifier, content: finalContent, trigger: nil)
                    UNUserNotificationCenter.current().add(req, withCompletionHandler: nil)
                    self.trackNotifiedPeer(recordId: recordId, peerId: message.id.peerId)
                }

                if let photoMedia {
                    self.resolvePhotoAttachment(account: account, message: message, image: photoMedia, completion: deliver)
                } else {
                    deliver(nil)
                }
            }
        }
    }

    private func handleIncomingReactions(
        recordId: AccountRecordId,
        account: Account,
        reactions: [(reactionAuthor: Peer, reaction: MessageReaction.Reaction, message: Message, timestamp: Int32)]
    ) {
        guard UIApplication.shared.applicationState != .active else {
            return
        }

        for item in reactions {
            if item.reactionAuthor.id == account.peerId {
                continue
            }
            let message = item.message
            guard let chatPeer = message.peers[message.id.peerId] else {
                continue
            }
            if GGNotificationFilter.inAppDecision(message: message, accountId: account.id) == .disabled {
                continue
            }

            let emoji: String
            switch item.reaction {
            case let .builtin(value):
                emoji = value
            case .custom:
                emoji = "✨"
            case .stars:
                emoji = "⭐️"
            }

            let hideContent = self.isAppLocked || GGContentPrivacyHooks.hidesContent(accountId: account.id, peerId: message.id.peerId)
            let identifier = "r\(message.id.peerId.toInt64()):\(message.id.id):\(item.reactionAuthor.id.toInt64())"
            let userInfo: [AnyHashable: Any] = [
                "peerId": message.id.peerId.toInt64(),
                "accountId": account.id.int64,
                "messageId.namespace": message.id.namespace,
                "messageId.id": message.id.id
            ]
            let playSound = self.shouldPlaySound(for: message.id.peerId)

            if hideContent {
                let content = UNMutableNotificationContent()
                content.title = "Ghostgram" + self.recipientAccountSuffix(for: recordId)
                content.body = "Новая реакция"
                content.sound = playSound ? .default : nil
                content.threadIdentifier = "\(message.id.peerId.toInt64())"
                content.categoryIdentifier = "t"
                content.userInfo = userInfo
                let req = UNNotificationRequest(identifier: identifier, content: content, trigger: nil)
                UNUserNotificationCenter.current().add(req, withCompletionHandler: nil)
                self.trackNotifiedPeer(recordId: recordId, peerId: message.id.peerId)
                continue
            }

            let authorName = EnginePeer(item.reactionAuthor).compactDisplayTitle
            let chatTitle = EnginePeer(chatPeer).compactDisplayTitle
            let baseTitle = (chatPeer.id == item.reactionAuthor.id || chatTitle.isEmpty) ? authorName : chatTitle
            let displayTitle = (baseTitle.isEmpty ? "Ghostgram" : baseTitle) + self.recipientAccountSuffix(for: recordId)

            let snippet: String
            if !message.text.isEmpty {
                let trimmed = message.text.trimmingCharacters(in: .whitespacesAndNewlines)
                if trimmed.count > 48 {
                    snippet = String(trimmed.prefix(48)) + "…"
                } else {
                    snippet = trimmed
                }
            } else {
                snippet = self.formatMessageBody(message)
            }

            let bodyText: String
            if chatPeer.id == item.reactionAuthor.id {
                bodyText = "\(emoji) отреагировал(а) на «\(snippet)»"
            } else {
                bodyText = "\(authorName): \(emoji) на «\(snippet)»"
            }

            self.resolveAvatarPngData(account: account, peer: item.reactionAuthor) { [weak self] avatarData in
                guard let self else {
                    return
                }
                let content = UNMutableNotificationContent()
                content.title = displayTitle
                content.body = bodyText
                content.sound = playSound ? .default : nil
                content.threadIdentifier = "\(message.id.peerId.toInt64())"
                content.categoryIdentifier = "t"
                content.userInfo = userInfo

                let finalContent = self.applyCommunicationIntent(
                    content: content,
                    peerId: item.reactionAuthor.id,
                    donatedName: baseTitle,
                    displayedName: displayTitle,
                    body: bodyText,
                    avatarPngData: avatarData
                )
                let req = UNNotificationRequest(identifier: identifier, content: finalContent, trigger: nil)
                UNUserNotificationCenter.current().add(req, withCompletionHandler: nil)
                self.trackNotifiedPeer(recordId: recordId, peerId: message.id.peerId)
            }
        }
    }

    private func categoryIdentifier(for peer: Peer) -> String {
        if let channel = peer as? TelegramChannel {
            if case .broadcast = channel.info {
                return "c"
            }
            return "gr"
        }
        if peer is TelegramGroup {
            return "gr"
        }
        return "r"
    }

    private func formatDuration(_ seconds: Int) -> String {
        let clamped = max(0, seconds)
        let mins = clamped / 60
        let secs = clamped % 60
        return String(format: "%d:%02d", mins, secs)
    }

    private func formatMessageBody(_ message: Message) -> String {
        let caption = message.text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let media = message.media.first else {
            return caption.isEmpty ? "Новое сообщение" : caption
        }

        if media is TelegramMediaImage {
            return caption.isEmpty ? "📷 Фото" : "📷 \(caption)"
        }
        if let file = media as? TelegramMediaFile {
            if file.isVoice {
                var dur = 0
                for attr in file.attributes {
                    if case let .Audio(_, duration, _, _, _) = attr {
                        dur = duration
                        break
                    }
                }
                return dur > 0 ? "🎤 Голосовое сообщение (\(self.formatDuration(dur)))" : "🎤 Голосовое сообщение"
            }
            if file.isInstantVideo {
                var dur = 0
                for attr in file.attributes {
                    if case let .Video(duration, _, _, _, _, _) = attr {
                        dur = Int(duration.rounded())
                        break
                    }
                }
                return dur > 0 ? "🎥 Видеосообщение (\(self.formatDuration(dur)))" : "🎥 Видеосообщение"
            }
            if file.isSticker {
                var emoji = ""
                for attr in file.attributes {
                    if case let .Sticker(displayText, _, _) = attr {
                        emoji = displayText
                        break
                    }
                }
                return emoji.isEmpty ? "🎨 Стикер" : "\(emoji) Стикер"
            }
            if file.isAnimated {
                return caption.isEmpty ? "GIF" : "GIF · \(caption)"
            }
            if file.isVideo {
                return caption.isEmpty ? "🎥 Видео" : "🎥 \(caption)"
            }
            if file.isMusic {
                var title: String?
                for attr in file.attributes {
                    if case let .Audio(_, _, audioTitle, _, _) = attr {
                        title = audioTitle
                        break
                    }
                }
                let label = (title?.isEmpty == false) ? title! : (file.fileName ?? "Аудио")
                return caption.isEmpty ? "🎵 \(label)" : "🎵 \(label) · \(caption)"
            }
            let fileLabel = file.fileName ?? "Файл"
            return caption.isEmpty ? "📎 \(fileLabel)" : "📎 \(caption)"
        }
        if media is TelegramMediaMap {
            return "📍 Геолокация"
        }
        if media is TelegramMediaContact {
            return "👤 Контакт"
        }
        if let poll = media as? TelegramMediaPoll {
            return "📊 \(poll.text)"
        }
        return caption.isEmpty ? "Новое сообщение" : caption
    }

    private func applyCommunicationIntent(
        content: UNMutableNotificationContent,
        peerId: PeerId,
        donatedName: String,
        displayedName: String,
        body: String,
        avatarPngData: Data?
    ) -> UNNotificationContent {
        guard #available(iOS 15.0, *) else {
            return content
        }
        let senderImage: INImage? = avatarPngData.map { INImage(imageData: $0) }

        func buildIntent(name: String) -> INSendMessageIntent {
            var components = PersonNameComponents()
            components.nickname = name
            let senderPerson = INPerson(
                personHandle: INPersonHandle(value: "\(peerId.toInt64())", type: .unknown),
                nameComponents: components,
                displayName: name,
                image: senderImage,
                contactIdentifier: nil,
                customIdentifier: "\(peerId.toInt64())",
                isMe: false,
                suggestionType: .none
            )
            let mePerson = INPerson(
                personHandle: INPersonHandle(value: "0", type: .unknown),
                nameComponents: nil,
                displayName: nil,
                image: nil,
                contactIdentifier: nil,
                customIdentifier: nil,
                isMe: true,
                suggestionType: .none
            )
            let intent = INSendMessageIntent(
                recipients: [mePerson],
                outgoingMessageType: .outgoingMessageText,
                content: body,
                speakableGroupName: INSpeakableString(spokenPhrase: name),
                conversationIdentifier: "\(peerId.toInt64())",
                serviceName: nil,
                sender: senderPerson,
                attachments: nil
            )
            if let senderImage {
                intent.setImage(senderImage, forParameterNamed: \.sender)
            }
            return intent
        }

        let donatedIntent = buildIntent(name: donatedName)
        let interaction = INInteraction(intent: donatedIntent, response: nil)
        interaction.direction = .incoming
        interaction.donate(completion: nil)

        let displayedIntent = (displayedName == donatedName) ? donatedIntent : buildIntent(name: displayedName)
        if let updated = try? content.updating(from: displayedIntent) {
            return updated
        }
        return content
    }

    private func resolveAvatarPngData(account: Account, peer: Peer, completion: @escaping (Data?) -> Void) {
        if let cached = self.avatarCache[peer.id] {
            completion(cached)
            return
        }

        let mediaBox = account.postbox.mediaBox
        if let rep = smallestImageRepresentation(peer.profileImageRepresentations) {
            if let path = mediaBox.completedResourcePath(rep.resource),
               let pngData = self.renderCircularAvatar(fromFilePath: path) {
                self.storeCachedAvatar(pngData, for: peer.id)
                completion(pngData)
                return
            }

            if let peerRef = PeerReference(peer) {
                let fetchDisp = fetchedMediaResource(
                    mediaBox: mediaBox,
                    userLocation: .other,
                    userContentType: .avatar,
                    reference: .avatar(peer: peerRef, resource: rep.resource),
                    statsCategory: .generic
                ).start()

                let dataDisp = MetaDisposable()
                let fallbackLetters = peer.displayLetters
                let peerId = peer.id

                dataDisp.set((mediaBox.resourceData(rep.resource)
                |> filter { $0.complete }
                |> take(1)
                |> map { Optional($0.path) }
                |> timeout(1.4, queue: .mainQueue(), alternate: .single(nil))
                |> deliverOnMainQueue).start(next: { [weak self] path in
                    fetchDisp.dispose()
                    guard let self else {
                        completion(nil)
                        return
                    }
                    if let path, let pngData = self.renderCircularAvatar(fromFilePath: path) {
                        self.storeCachedAvatar(pngData, for: peerId)
                        completion(pngData)
                    } else {
                        completion(self.renderInitialsAvatar(letters: fallbackLetters, peerId: peerId))
                    }
                }))
                self.pendingFetchDisposables.add(dataDisp)
                return
            }
        }

        completion(self.renderInitialsAvatar(letters: peer.displayLetters, peerId: peer.id))
    }

    private func resolvePhotoAttachment(
        account: Account,
        message: Message,
        image: TelegramMediaImage,
        completion: @escaping (UNNotificationAttachment?) -> Void
    ) {
        let sorted = image.representations.sorted { $0.dimensions.width < $1.dimensions.width }
        let chosen = sorted.first(where: { $0.dimensions.width >= 320 }) ?? largestImageRepresentation(image.representations) ?? smallestImageRepresentation(image.representations)
        guard let rep = chosen else {
            completion(nil)
            return
        }

        let mediaBox = account.postbox.mediaBox
        if let path = mediaBox.completedResourcePath(rep.resource) {
            completion(self.makeImageAttachment(fromFilePath: path))
            return
        }

        let fetchDisp = fetchedMediaResource(
            mediaBox: mediaBox,
            userLocation: .peer(message.id.peerId),
            userContentType: .image,
            reference: .media(media: .message(message: MessageReference(message), media: image), resource: rep.resource),
            statsCategory: .image
        ).start()

        let dataDisp = MetaDisposable()
        dataDisp.set((mediaBox.resourceData(rep.resource)
        |> filter { $0.complete }
        |> take(1)
        |> map { Optional($0.path) }
        |> timeout(1.2, queue: .mainQueue(), alternate: .single(nil))
        |> deliverOnMainQueue).start(next: { [weak self] path in
            fetchDisp.dispose()
            guard let self, let path else {
                completion(nil)
                return
            }
            completion(self.makeImageAttachment(fromFilePath: path))
        }))
        self.pendingFetchDisposables.add(dataDisp)
    }

    private func makeImageAttachment(fromFilePath path: String) -> UNNotificationAttachment? {
        let tmpDir = URL(fileURLWithPath: NSTemporaryDirectory(), isDirectory: true)
            .appendingPathComponent("gg-notif-attachments", isDirectory: true)
        let _ = try? FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        let dst = tmpDir.appendingPathComponent("\(UUID().uuidString).jpg")
        do {
            try FileManager.default.copyItem(at: URL(fileURLWithPath: path), to: dst)
            return try UNNotificationAttachment(identifier: "img", url: dst, options: nil)
        } catch {
            let _ = try? FileManager.default.removeItem(at: dst)
            return nil
        }
    }

    private func storeCachedAvatar(_ data: Data, for peerId: PeerId) {
        if self.avatarCache.count >= 250 {
            self.avatarCache.removeAll(keepingCapacity: true)
        }
        self.avatarCache[peerId] = data
    }

    private func renderCircularAvatar(fromFilePath path: String) -> Data? {
        guard let image = UIImage(contentsOfFile: path) else {
            return nil
        }
        let size = CGSize(width: 128.0, height: 128.0)
        let renderer = UIGraphicsImageRenderer(size: size)
        let rendered = renderer.image { ctx in
            let rect = CGRect(origin: .zero, size: size)
            ctx.cgContext.addEllipse(in: rect)
            ctx.cgContext.clip()
            let scale = max(size.width / max(1.0, image.size.width), size.height / max(1.0, image.size.height))
            let drawSize = CGSize(width: image.size.width * scale, height: image.size.height * scale)
            let drawOrigin = CGPoint(x: (size.width - drawSize.width) * 0.5, y: (size.height - drawSize.height) * 0.5)
            image.draw(in: CGRect(origin: drawOrigin, size: drawSize))
        }
        return rendered.pngData()
    }

    private func renderInitialsAvatar(letters: [String], peerId: PeerId) -> Data? {
        let palette: [(UIColor, UIColor)] = [
            (UIColor(red: 1.00, green: 0.53, blue: 0.37, alpha: 1.0), UIColor(red: 0.90, green: 0.32, blue: 0.31, alpha: 1.0)),
            (UIColor(red: 1.00, green: 0.72, blue: 0.32, alpha: 1.0), UIColor(red: 0.95, green: 0.49, blue: 0.21, alpha: 1.0)),
            (UIColor(red: 0.67, green: 0.53, blue: 0.98, alpha: 1.0), UIColor(red: 0.48, green: 0.37, blue: 0.91, alpha: 1.0)),
            (UIColor(red: 0.46, green: 0.85, blue: 0.49, alpha: 1.0), UIColor(red: 0.25, green: 0.68, blue: 0.35, alpha: 1.0)),
            (UIColor(red: 0.36, green: 0.82, blue: 0.89, alpha: 1.0), UIColor(red: 0.20, green: 0.63, blue: 0.82, alpha: 1.0)),
            (UIColor(red: 0.38, green: 0.68, blue: 0.98, alpha: 1.0), UIColor(red: 0.22, green: 0.48, blue: 0.91, alpha: 1.0)),
            (UIColor(red: 0.98, green: 0.51, blue: 0.70, alpha: 1.0), UIColor(red: 0.86, green: 0.31, blue: 0.54, alpha: 1.0))
        ]
        let idx = Int(abs(peerId.id._internalGetInt64Value()) % Int64(palette.count))
        let colors = palette[idx]
        let text = letters.prefix(2).joined().uppercased()

        let size = CGSize(width: 128.0, height: 128.0)
        let renderer = UIGraphicsImageRenderer(size: size)
        let rendered = renderer.image { ctx in
            let rect = CGRect(origin: .zero, size: size)
            ctx.cgContext.addEllipse(in: rect)
            ctx.cgContext.clip()
            let cgColors = [colors.0.cgColor, colors.1.cgColor] as CFArray
            if let gradient = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: cgColors, locations: [0.0, 1.0]) {
                ctx.cgContext.drawLinearGradient(
                    gradient,
                    start: CGPoint(x: size.width * 0.5, y: 0.0),
                    end: CGPoint(x: size.width * 0.5, y: size.height),
                    options: []
                )
            }
            if !text.isEmpty {
                let attrs: [NSAttributedString.Key: Any] = [
                    .font: UIFont.systemFont(ofSize: 52.0, weight: .semibold),
                    .foregroundColor: UIColor.white
                ]
                let nsText = text as NSString
                let textSize = nsText.size(withAttributes: attrs)
                let drawRect = CGRect(
                    x: (size.width - textSize.width) * 0.5,
                    y: (size.height - textSize.height) * 0.5,
                    width: textSize.width,
                    height: textSize.height
                )
                nsText.draw(in: drawRect, withAttributes: attrs)
            }
        }
        return rendered.pngData()
    }
}
"""
with open("submodules/TelegramUI/Sources/GGSideloadNotifications.swift", "w", encoding="utf-8") as f:
    f.write(gg_notif_swift)
print("Created submodules/TelegramUI/Sources/GGSideloadNotifications.swift.")

for allowlist in (
    "submodules/Postbox/AllowedImporters.txt",
    "submodules/Postbox/AllowedPostboxAccess.txt",
):
    entry = "submodules/TelegramUI/Sources/GGSideloadNotifications.swift"
    with open(allowlist, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    if entry not in lines:
        lines.append(entry)
        lines = sorted(lines)
        with open(allowlist, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        print(f"Added {entry} to {allowlist}.")

# 4a) AppDelegate.swift: wire GGSideloadBackgroundNotifier + guard ALL registerForRemoteNotifications sites
app_del_path = "submodules/TelegramUI/Sources/AppDelegate.swift"
replace_once(
    app_del_path,
    "    private var pushRegistry: PKPushRegistry?",
    "    private var pushRegistry: PKPushRegistry?\n    private var sideloadNotifier: GGSideloadBackgroundNotifier?",
    "add sideloadNotifier property",
)
replace_once(
    app_del_path,
    "            setPresentationCall = { call in\n                notificationManager.setNotificationCall(call, strings: sharedContext.currentPresentationData.with({ $0 }).strings)\n            }",
    "            self.sideloadNotifier = GGSideloadBackgroundNotifier(sharedContext: sharedContext, appLockContext: appLockContext)\n            setPresentationCall = { call in\n                notificationManager.setNotificationCall(call, strings: sharedContext.currentPresentationData.with({ $0 }).strings)\n            }",
    "initialize sideloadNotifier",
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

# 4b) SharedWakeupManager.swift: resilient silent audio keep-alive (interruption + reset + critical battery)
wakeup_path = "submodules/TelegramUI/Sources/SharedWakeupManager.swift"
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
                self?.owner?.ggUpdateSideloadKeepAlive()
            }
        }
    }

    private var silenceAudioRenderer: MediaPlayerAudioRenderer?
    private var ggSilentKeepAlivePlayer: AVAudioPlayer?
    private var ggKeepAliveBridge: GGKeepAliveObserverBridge?""",
    "add ggSilentKeepAlivePlayer and interruption bridge",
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
        self.ggSilentKeepAlivePlayer = nil""",
    "cleanup keep-alive observers in deinit",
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
    "        let ggSideloadKeepAlive = self.ggShouldKeepSideloadAlive()\n        if self.inForeground || self.hasActiveAudioSession || self.isInBackgroundExtension || self.backgroundProcessingTaskId != nil || self.backgroundStoryProcessingTaskId != nil || hasBackgroundLocationTask || (hasTasks && self.currentExternalCompletion != nil) || self.activeExplicitExtensionTimer != nil || self.silenceAudioRenderer != nil || ggSideloadKeepAlive {",
    "keep transactions enabled in sideload background",
)
replace_once(
    wakeup_path,
    "                if (self.inForeground && primary) || !tasks.isEmpty || (self.activeExplicitExtensionTimer != nil && primary) {",
    "                if (self.inForeground && primary) || !tasks.isEmpty || (self.activeExplicitExtensionTimer != nil && primary) || ggSideloadKeepAlive {",
    "keep service task master in sideload background",
)

keep_alive_helper = r"""    private func ggShouldKeepSideloadAlive() -> Bool {
        guard getenv("GG_SIDELOAD_FALLBACK") != nil else {
            return false
        }
        if ProcessInfo.processInfo.isLowPowerModeEnabled {
            let level = UIDevice.current.batteryLevel
            if level >= 0.0 && level <= 0.15 {
                return false
            }
        }
        return true
    }

    private func ggEnsureKeepAliveObservers() {
        guard self.ggKeepAliveBridge == nil else {
            return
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

        if !self.inForeground && !self.hasActiveAudioSession && self.ggShouldKeepSideloadAlive() {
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
replace_once(wakeup_path, "    private func updateAccounts(", keep_alive_helper, "add resilient ggUpdateSideloadKeepAlive method")
