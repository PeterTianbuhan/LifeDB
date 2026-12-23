package io.github.petertianbuhan.liferecord;

import android.app.Notification;
import android.app.NotificationManager;
import android.content.ComponentName;
import android.content.Context;
import android.os.Bundle;
import android.service.notification.NotificationListenerService;
import android.service.notification.StatusBarNotification;

import java.util.LinkedHashMap;
import java.util.Map;

/**
 * Reads payment and order notifications (支付宝, 微信支付, 外卖, 快递, 银行短信) into the event log.
 * The system binds this service on its own once notification access is granted; it costs nothing
 * between notifications. Only what {@link PaymentFilter} keeps is written; the rest is never stored.
 */
public final class PaymentNotificationService extends NotificationListenerService {
    private static final int REMEMBERED = 200;

    /** Apps re-post the same notification when they update it; log each text once. */
    private final Map<String, Boolean> seen = new LinkedHashMap<String, Boolean>(REMEMBERED, 0.75f, true) {
        @Override
        protected boolean removeEldestEntry(Map.Entry<String, Boolean> eldest) {
            return size() > REMEMBERED;
        }
    };

    static boolean accessGranted(Context context) {
        NotificationManager manager = context.getSystemService(NotificationManager.class);
        return manager != null && manager.isNotificationListenerAccessGranted(
                new ComponentName(context, PaymentNotificationService.class));
    }

    @Override
    public void onNotificationPosted(StatusBarNotification posted) {
        if (!Settings.wantRunning(this) || !Settings.enabled(this,"payments")) {
            return; // stopped on purpose: record nothing, same as the microphone
        }
        Notification notification = posted.getNotification();
        if (notification == null || (notification.flags & Notification.FLAG_GROUP_SUMMARY) != 0) {
            return;
        }
        Bundle extras = notification.extras;
        String title = string(extras.getCharSequence(Notification.EXTRA_TITLE));
        String text = string(extras.getCharSequence(Notification.EXTRA_BIG_TEXT));
        if (text.isEmpty()) {
            text = string(extras.getCharSequence(Notification.EXTRA_TEXT));
        }
        String label = PaymentFilter.label(posted.getPackageName(), title, text);
        if (label == null) {
            return;
        }
        String stored = PaymentFilter.textToStore(label, text);
        String key = posted.getPackageName() + '\n' + title + '\n' + stored;
        synchronized (seen) {
            if (seen.put(key, Boolean.TRUE) != null) {
                return;
            }
        }
        EventLog.shared(this).log("payment_notice", posted.getPostTime(),
                "app", label, "package", posted.getPackageName(),
                "title", PaymentFilter.clean(title), "text", stored);
    }

    @Override
    public void onListenerDisconnected() {
        // The system unbinds listeners under memory pressure; ask to be bound again.
        requestRebind(new ComponentName(this, PaymentNotificationService.class));
    }

    private static String string(CharSequence value) {
        return value == null ? "" : value.toString();
    }
}
