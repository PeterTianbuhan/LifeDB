package io.github.petertianbuhan.liferecord;

import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.PowerManager;

/**
 * Uploads the photo outbox away from the share screen. The files stay on disk, so a later
 * open of the app, or the recorder's own retry, sends whatever this pass could not.
 */
public final class PhotoUploadService extends Service {
    private final Object gate = new Object();
    private HandlerThread thread;
    private Handler io;
    private PowerManager.WakeLock wakeLock;
    private int posted;
    private int latestStartId;

    static void start(Context context) {
        context.startForegroundService(new Intent(context, PhotoUploadService.class));
    }

    @Override
    public void onCreate() {
        super.onCreate();
        thread = new HandlerThread("liferecord-photos");
        thread.start();
        io = new Handler(thread.getLooper());
        wakeLock = ((PowerManager) getSystemService(POWER_SERVICE))
                .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "liferecord:photos");
        wakeLock.setReferenceCounted(false);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        PhotoUpload.ensureChannel(this);
        startForeground(PhotoUpload.NOTIFICATION, PhotoUpload.uploading(this),
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        synchronized (gate) {
            latestStartId = startId;
            int ticket = ++posted;
            io.post(() -> drainAndStop(ticket));
        }
        return START_NOT_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onDestroy() {
        thread.quitSafely();
        super.onDestroy();
    }

    private void drainAndStop(int ticket) {
        PhotoUpload.Outcome outcome = null;
        if (!wakeLock.isHeld()) {
            wakeLock.acquire(10 * 60_000L);
        }
        try {
            outcome = PhotoUpload.drain(this);
        } finally {
            if (wakeLock.isHeld()) {
                wakeLock.release();
            }
            synchronized (gate) {
                if (ticket != posted) {
                    return;
                }
                try {
                    boolean any = outcome != null && (outcome.uploaded + outcome.rejected + outcome.left > 0
                            || outcome.notConfigured);
                    if (any) {
                        PhotoUpload.show(this, outcome);
                        stopForeground(STOP_FOREGROUND_DETACH);
                    } else {
                        stopForeground(STOP_FOREGROUND_REMOVE);
                    }
                } finally {
                    stopSelf(latestStartId);
                }
            }
        }
    }
}
