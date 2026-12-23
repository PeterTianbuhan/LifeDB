package io.github.petertianbuhan.liferecord;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.Context;

import java.io.IOException;
import java.util.List;

/** Sends queued photos, one request at a time. A file stays on disk until the server accepts it. */
final class PhotoUpload {
    static final String CHANNEL = "photos";
    static final int NOTIFICATION = 3;

    private static final Object DRAIN = new Object();

    static final class Outcome {
        final int uploaded;
        final int rejected;
        final int left;
        final boolean notConfigured;

        Outcome(int uploaded, int rejected, int left, boolean notConfigured) {
            this.uploaded = uploaded;
            this.rejected = rejected;
            this.left = left;
            this.notConfigured = notConfigured;
        }
    }

    private PhotoUpload() {
    }

    static Outcome drain(Context context) {
        synchronized (DRAIN) {
            PhotoOutbox outbox = new PhotoOutbox(PhotoOutbox.directory(Outbox.root(context)));
            List<PhotoOutbox.Item> items = outbox.pending();
            if (items.isEmpty()) {
                return new Outcome(0, 0, 0, false);
            }
            if (!Settings.serverConfigured(context)) {
                return new Outcome(0, 0, items.size(), true);
            }
            Uploader uploader = new Uploader(Settings.serverUrl(context), Settings.uploadToken(context));
            int uploaded = 0;
            int rejected = 0;
            for (PhotoOutbox.Item item : items) {
                try {
                    uploader.uploadPhoto(item.image, item.name, item.note);
                    outbox.delete(item);
                    uploaded++;
                } catch (Uploader.HttpError error) {
                    if (giveUp(error.code)) {
                        outbox.delete(item);
                        rejected++;
                    } else {
                        return new Outcome(uploaded, rejected, outbox.pending().size(), false);
                    }
                } catch (IOException error) {
                    return new Outcome(uploaded, rejected, outbox.pending().size(), false);
                }
            }
            return new Outcome(uploaded, rejected, 0, false);
        }
    }

    /** 4xx that will not start working on a later try. 401 and 429 stay queued. */
    private static boolean giveUp(int code) {
        return code == 400 || code == 404 || code == 413 || code == 415;
    }

    static void ensureChannel(Context context) {
        NotificationChannel channel = new NotificationChannel(CHANNEL,
                context.getString(R.string.channel_photos), NotificationManager.IMPORTANCE_DEFAULT);
        context.getSystemService(NotificationManager.class).createNotificationChannel(channel);
    }

    static Notification uploading(Context context) {
        return new Notification.Builder(context, CHANNEL)
                .setSmallIcon(R.drawable.ic_capture_notification)
                .setContentTitle(context.getString(R.string.notification_title))
                .setContentText(context.getString(R.string.photo_uploading))
                .setOngoing(true)
                .build();
    }

    static void show(Context context, Outcome outcome) {
        if (outcome.uploaded == 0 && outcome.rejected == 0 && outcome.left == 0 && !outcome.notConfigured) {
            return;
        }
        ensureChannel(context);
        Notification notification = new Notification.Builder(context, CHANNEL)
                .setSmallIcon(R.drawable.ic_capture_notification)
                .setContentTitle(context.getString(R.string.notification_title))
                .setContentText(text(context, outcome))
                .setAutoCancel(true)
                .build();
        context.getSystemService(NotificationManager.class).notify(NOTIFICATION, notification);
    }

    private static String text(Context context, Outcome outcome) {
        if (outcome.notConfigured) {
            return context.getString(R.string.upload_not_configured);
        }
        if (outcome.uploaded > 0 && outcome.left == 0 && outcome.rejected == 0) {
            return context.getString(R.string.photo_uploaded, outcome.uploaded);
        }
        if (outcome.uploaded > 0 && outcome.rejected > 0 && outcome.left == 0) {
            return context.getString(R.string.photo_uploaded_mixed, outcome.uploaded, outcome.rejected);
        }
        if (outcome.uploaded > 0) {
            return context.getString(R.string.photo_uploaded_partial, outcome.uploaded);
        }
        if (outcome.rejected > 0 && outcome.left == 0) {
            return context.getString(R.string.photo_rejected, outcome.rejected);
        }
        return context.getString(R.string.photo_failed);
    }
}
