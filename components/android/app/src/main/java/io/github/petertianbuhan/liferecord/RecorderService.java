package io.github.petertianbuhan.liferecord;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.location.Location;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.PowerManager;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.util.List;

/**
 * The one long-running piece: starts the sources, writes events, seals and uploads every hour,
 * sends a heartbeat every 10 minutes.
 */
public final class RecorderService extends Service implements
        AudioPipeline.Listener, MotionTracker.Listener, LocationTracker.Listener, PhoneStateTracker.Listener {

    static final String ACTION_START = BuildConfig.APPLICATION_ID + ".START";
    static final String ACTION_STOP = BuildConfig.APPLICATION_ID + ".STOP";
    static final String ACTION_MARK = BuildConfig.APPLICATION_ID + ".MARK";
    static final String ACTION_NETWORK = BuildConfig.APPLICATION_ID + ".NETWORK";
    static final String ACTION_AUDIO = BuildConfig.APPLICATION_ID + ".AUDIO";
    static final String ACTION_APPLY = BuildConfig.APPLICATION_ID + ".APPLY";
    static final String ACTION_UPLOAD = BuildConfig.APPLICATION_ID + ".UPLOAD";

    private static final String CHANNEL_STATUS = "status";
    private static final String CHANNEL_PROBLEM = "problem";
    private static final int NOTIFICATION_STATUS = 1;
    private static final int NOTIFICATION_PROBLEM = 2;
    private static final long HEARTBEAT_MS = 10 * 60_000L;
    private static final long RETRY_MS = 10 * 60_000L;
    private static final long SEAL_DELAY_AFTER_HOUR_MS = 60_000L;

    /** Read by the UI. */
    static volatile boolean running;
    static volatile boolean microphoneOk;
    static volatile boolean locationActive;
    static volatile long lastUploadAt;
    static volatile String lastUploadError = "";
    static volatile int pendingBatches;
    static volatile long startedAt;
    static volatile long nextUploadAt;
    /** Recording batches held back until the phone is on an unmetered network. */
    static volatile int waitingForWifi;

    private HandlerThread ioThread;
    private Handler io;
    private EventLog events;
    private Outbox outbox;
    private AudioPipeline audio;
    private AudioParts.Result recovery;
    private MotionTracker motion;
    private LocationTracker location;
    private PhoneStateTracker phone;
    private ConnectionTracker connection;
    static final String ACTION_USAGE = BuildConfig.APPLICATION_ID + ".USAGE";
    private PowerManager.WakeLock uploadLock;
    private String version = "";
    private int foregroundTypes;
    private final Runnable audioHeartbeat = () -> { if (running) sendHeartbeat(true); };

    private final Runnable hourlyUpload = new Runnable() {
        @Override
        public void run() {
            sealAndUpload(false);
            scheduleNextHour();
        }
    };

    private final Runnable retryUpload = () -> uploadPending();

    private final Runnable heartbeatTask = new Runnable() {
        @Override
        public void run() {
            if (!Settings.enabled(RecorderService.this,"upload")) return;
            if(running)UsageTimeline.collect(RecorderService.this,events);
            sendHeartbeat(true);
            io.postDelayed(this, HEARTBEAT_MS);
        }
    };

    static Intent intent(Context context, String action) {
        return new Intent(context, RecorderService.class).setAction(action);
    }

    @Override
    public void onCreate() {
        super.onCreate();
        createChannels();
        outbox = new Outbox(Outbox.root(this));
        events = EventLog.shared(this);
        ioThread = new HandlerThread("liferecord-io");
        ioThread.start();
        io = new Handler(ioThread.getLooper());
        PowerManager power = (PowerManager) getSystemService(POWER_SERVICE);
        uploadLock = power.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "liferecord:upload");
        uploadLock.setReferenceCounted(false);
        try {
            version = getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
        } catch (PackageManager.NameNotFoundException ignored) {
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent == null ? null : intent.getAction();
        if (ACTION_STOP.equals(action)) {
            Settings.setWantRunning(this, false);
            stopRecording("user");
            return START_NOT_STICKY;
        }
        if (ACTION_USAGE.equals(action)) {
            if(running)io.post(()->{
                UsageTimeline.collect(this,events);
                if(running && Settings.enabled(this,"upload"))sealAndUpload(true);
            });
            return running ? START_STICKY : START_NOT_STICKY;
        }
        if (ACTION_MARK.equals(action)) {
            if (running) {
                events.log("mark", System.currentTimeMillis());
                updateStatusNotification(getString(R.string.notification_marked));
            }
            return running ? START_STICKY : START_NOT_STICKY;
        }
        if (ACTION_UPLOAD.equals(action)) {
            if (running) {
                io.post(() -> sealAndUpload(true));
            }
            return running ? START_STICKY : START_NOT_STICKY;
        }
        if (ACTION_NETWORK.equals(action)) {
            io.removeCallbacks(heartbeatTask);
            io.removeCallbacks(retryUpload);
            if (running && Settings.enabled(this,"upload")) {
                io.post(heartbeatTask);
                io.post(this::uploadPending);
            }
            return running ? START_STICKY : START_NOT_STICKY;
        }
        if (ACTION_AUDIO.equals(action)) {
            if (!running) {
                stopSelf();
                return START_NOT_STICKY;
            }
            applyAudio();
            return START_STICKY;
        }
        if (ACTION_APPLY.equals(action) && running) {
            long previousStart=startedAt;
            io.removeCallbacks(heartbeatTask);
            io.removeCallbacks(retryUpload);
            io.removeCallbacks(hourlyUpload);
            stopSources();
            running = false;
            events.log("service_stop", System.currentTimeMillis(), "reason", "preset");
            startRecording(false);
            if (running) startedAt=previousStart;
            return START_STICKY;
        }
        // ACTION_START, or null when Android restarts the service after killing it.
        boolean restartedBySystem = intent == null;
        if (restartedBySystem && !Settings.wantRunning(this)) {
            stopSelf();
            return START_NOT_STICKY;
        }
        if (!running) {
            Settings.setWantRunning(this, true);
            startRecording(restartedBySystem);
        } else {
            // Every startForegroundService() call must be answered with startForeground().
            startForeground(NOTIFICATION_STATUS, buildStatusNotification(getString(R.string.notification_running)), foregroundTypes);
        }
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onDestroy() {
        if (running) {
            // Killed or stopped without ACTION_STOP; leave wantRunning as is so a restart resumes.
            stopSources();
            events.log("service_stop", System.currentTimeMillis(), "reason", "destroyed");
            events.close();
            running = false;
        }
        ioThread.quitSafely();
        super.onDestroy();
    }

    private void startRecording(boolean restartedBySystem) {
        boolean hasMic = Settings.enabled(this,"mic") && granted(Manifest.permission.RECORD_AUDIO);
        boolean hasLocation = Settings.enabled(this,"gps") && (granted(Manifest.permission.ACCESS_FINE_LOCATION) || granted(Manifest.permission.ACCESS_COARSE_LOCATION));
        int types = 0;
        if (hasMic) {
            types |= ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE;
        }
        if (hasLocation) {
            types |= ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION;
        }
        if (types == 0) {
            stopSelf();
            return;
        }
        try {
            startForeground(NOTIFICATION_STATUS, buildStatusNotification(getString(R.string.notification_running)), types);
        } catch (RuntimeException error) {
            // Android 14+ refuses microphone/location services started from the background.
            notifyProblem(getString(R.string.problem_restart_blocked));
            stopSelf();
            return;
        }
        foregroundTypes = types;
        running = true;
        startedAt = System.currentTimeMillis();
        long now = System.currentTimeMillis();
        AudioQuality quality = hasMic ? Settings.audioQuality(this) : AudioQuality.OFF;
        events.log("service_start", now, "restarted", restartedBySystem, "app_version", version,
                "microphone", hasMic, "location", hasLocation, "audio_mode", quality.mode(),
                "audio_quality", quality.id);

        motion = null; location = null; phone = null;
        startAudio(quality);
        if (Settings.enabled(this,"activity")) {
            motion = new MotionTracker(this,io,this);
            motion.start();
            phone = new PhoneStateTracker(this,io,this);
            phone.start();
            connection=new ConnectionTracker(this,events);
            connection.start(io);
        }
        if (hasLocation) {
            location = new LocationTracker(this,io,this);
            location.start(motion == null || motion.isMoving());
            locationActive = location.isActive();
        }
        UsageTimeline.resume(this);
        io.post(() -> {
            UsageTimeline.collect(this, events);
            recoverAudio();
            // Include already finalized audio if the process died between recovery and sealing.
            try {
                outbox.seal(0, android.os.Build.MODEL, version);
            } catch (IOException error) {
                lastUploadError = "录音打包失败：" + error.getMessage();
            }
        });
        cancelProblem();
        scheduleNextHour();
        io.post(heartbeatTask);
        io.post(this::uploadPending);
    }

    private void recoverAudio() {
        AudioParts.Result result = AudioParts.recover(outbox.audioDirectory(), this::onSegment);
        if (result.recovered + result.empty + result.preserved + result.failed > 0) recovery = result;
    }

    private void startAudio(AudioQuality quality) {
        microphoneOk = quality != AudioQuality.OFF;
        if (microphoneOk) {
            audio = new AudioPipeline(outbox.audioDirectory(), this, quality);
            audio.start();
        }
    }

    private void stopAudio() {
        if (audio != null) {
            audio.stop();
            audio = null;
        }
        microphoneOk = false;
    }

    /** Change only the microphone. GPS, sensor listeners, the timer and uploads stay in place. */
    private void applyAudio() {
        AudioQuality next = Settings.audioQuality(this);
        if (next != AudioQuality.OFF && !granted(Manifest.permission.RECORD_AUDIO)) {
            next = AudioQuality.OFF;
            Settings.setAudioQuality(this, next);
        }
        if ((audio == null && next == AudioQuality.OFF)
                || (audio != null && audio.quality == next && microphoneOk)) return;
        stopAudio();
        int types = foregroundTypes & ~ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE;
        if (next != AudioQuality.OFF) types |= ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE;
        if (types == 0) {
            Settings.setWantRunning(this, false);
            stopRecording("user");
            return;
        }
        if (types != foregroundTypes) {
            try {
                startForeground(NOTIFICATION_STATUS,
                        buildStatusNotification(getString(R.string.notification_running)), types);
                foregroundTypes = types;
            } catch (RuntimeException denied) {
                onAudioError(getString(R.string.problem_restart_blocked));
                return;
            }
        }
        cancelProblem();
        events.log("audio_change", System.currentTimeMillis(),
                "audio_quality", next.id, "audio_mode", next.mode());
        startAudio(next);
        io.removeCallbacks(audioHeartbeat);
        io.postDelayed(audioHeartbeat, 1200L);
    }

    private void stopRecording(String reason) {
        if (!running) {
            stopSelf();
            return;
        }
        UsageTimeline.pause(this);
        running = false;
        stopSources();
        events.log("service_stop", System.currentTimeMillis(), "reason", reason);
        events.close();
        io.removeCallbacksAndMessages(null);
        io.post(() -> {
            sealAndUpload(true);
            sendHeartbeat(false);
            if(!running) {
                stopForeground(STOP_FOREGROUND_REMOVE);
                stopSelf();
            }
        });
    }

    private void stopSources() {
        if(connection!=null){connection.stop();connection=null;}
        stopAudio();
        if (motion != null) {
            motion.stop();
        }
        if (location != null) {
            location.stop();
        }
        if (phone != null) {
            phone.stop();
        }
        locationActive = false;
    }

    // ---- upload ------------------------------------------------------------------------------

    private void scheduleNextHour() {
        io.removeCallbacks(hourlyUpload);
        long now = System.currentTimeMillis();
        long nextHour = (now / EventLog.HOUR_MS + 1) * EventLog.HOUR_MS;
        nextUploadAt = nextHour + SEAL_DELAY_AFTER_HOUR_MS;
        io.postDelayed(hourlyUpload, nextUploadAt - now);
    }

    /** Runs on the I/O thread. {@code everything} also seals the current hour (used when stopping). */
    private void sealAndUpload(boolean everything) {
        recoverAudio();
        if(running)UsageTimeline.collect(this,events);
        long currentHour = System.currentTimeMillis() / EventLog.HOUR_MS;
        long beforeHour = everything ? Long.MAX_VALUE : currentHour;
        if (everything) {
            events.close();
        } else {
            events.closeIfBefore(currentHour);
        }
        try {
            outbox.seal(beforeHour, android.os.Build.MODEL, version);
        } catch (IOException error) {
            lastUploadError = "打包失败：" + error.getMessage();
        }
        int dropped = Settings.enabled(this,"upload") ? outbox.enforceLimit() : 0;
        if (dropped > 0 && running) {
            events.log("backlog_dropped", System.currentTimeMillis(), "batches", dropped);
        }
        uploadPending();
    }

    private void uploadPending() {
        AlbumJob.check(this, false);
        io.removeCallbacks(retryUpload);
        if (!Settings.enabled(this,"upload")) {
            pendingBatches=outbox.pending().size();
            waitingForWifi=0;
            return;
        }
        List<File> batches = outbox.pending();
        if (onMeteredNetwork()) {
            List<File> now = new java.util.ArrayList<>();
            for (File batch : batches) {
                if (!Outbox.isAudioBatch(batch)) {
                    now.add(batch);
                }
            }
            waitingForWifi = batches.size() - now.size();
            batches = now;
        } else {
            waitingForWifi = 0;
        }
        pendingBatches = batches.size();
        if (batches.isEmpty()) {
            uploadPhotos();
            return;
        }
        if (!Settings.serverConfigured(this)) {
            lastUploadError = getString(R.string.upload_not_configured);
            uploadPhotos();
            return;
        }
        Uploader uploader = new Uploader(Settings.serverUrl(this), Settings.uploadToken(this));
        List<UploadHistory.Entry> history = UploadHistory.load(this);
        uploadLock.acquire(10 * 60_000L);
        try {
            for (File batch : batches) {
                if (!Settings.enabled(this,"upload")) break;
                UploadHistory.Entry entry = UploadHistory.describe(batch);
                try {
                    boolean retry = history.stream().anyMatch(previous -> previous.batch.equals(entry.batch));
                    uploader.upload(batch, retry);
                } catch (IOException error) {
                    UploadHistory.record(this, entry, error);
                    throw error;
                }
                UploadHistory.record(this, entry, null);
                outbox.delete(batch);
                pendingBatches--;
                lastUploadAt = System.currentTimeMillis();
                lastUploadError = "";
            }
        } catch (IOException error) {
            lastUploadError = UploadHistory.humanize(error);
            if (running) {
                io.postDelayed(retryUpload, RETRY_MS);
                nextUploadAt = Math.min(nextUploadAt, System.currentTimeMillis() + RETRY_MS);
            }
        } finally {
            uploadLock.release();
        }
        uploadPhotos();
    }

    /** Photos are not held for Wi-Fi. A failure joins the same retry as a batch. */
    private void uploadPhotos() {
        if (!Settings.enabled(this,"upload")) return;
        if (new PhotoOutbox(PhotoOutbox.directory(Outbox.root(this))).pending().isEmpty()) {
            return;
        }
        uploadLock.acquire(10 * 60_000L);
        try {
            PhotoUpload.Outcome outcome = PhotoUpload.drain(this);
            if (!outcome.notConfigured) {
                PhotoUpload.show(this, outcome);
            }
            if (outcome.left > 0 && !outcome.notConfigured && running) {
                io.removeCallbacks(retryUpload);
                io.postDelayed(retryUpload, RETRY_MS);
                nextUploadAt = Math.min(nextUploadAt, System.currentTimeMillis() + RETRY_MS);
            }
        } finally {
            if (uploadLock.isHeld()) {
                uploadLock.release();
            }
        }
    }

    private boolean onMeteredNetwork() {
        android.net.ConnectivityManager connectivity = getSystemService(android.net.ConnectivityManager.class);
        return connectivity == null || connectivity.isActiveNetworkMetered();
    }

    private void sendHeartbeat(boolean recording) {
        if (!Settings.enabled(this,"upload")) return;
        if (!Settings.serverConfigured(this)) {
            return;
        }
        try {
            JSONObject status = new JSONObject()
                    .put("device_time", System.currentTimeMillis())
                    .put("recording", recording)
                    .put("want_running", Settings.wantRunning(this))
                    .put("microphone_ok", recording && microphoneOk)
                    .put("location_active", recording && locationActive)
                    .put("battery_percent", phone == null ? -1 : phone.batteryPercent())
                    .put("charging", phone != null && phone.charging())
                    .put("pending_batches", pendingBatches)
                    .put("waiting_for_wifi", waitingForWifi)
                    .put("audio_mode", Settings.audioQuality(this).mode())
                    .put("audio_quality", Settings.audioQuality(this).id)
                    .put("pending_bytes", outbox.backlogBytes())
                    .put("last_upload_error", lastUploadError)
                    .put("payment_notices", PaymentNotificationService.accessGranted(this))
                    .put("app_version", version)
                    .put("app_code", BuildConfig.VERSION_CODE);
            if (recovery != null) {
                status.put("audio_recovery", new JSONObject()
                        .put("recovered", recovery.recovered).put("duration_ms", recovery.durationMs)
                        .put("trimmed_bytes", recovery.trimmedBytes).put("empty", recovery.empty)
                        .put("preserved", recovery.preserved).put("failed", recovery.failed));
            }
            String reply = new Uploader(Settings.serverUrl(this), Settings.uploadToken(this)).heartbeat(status);
            AppUpdates.heartbeat(this, reply);
        } catch (IOException | JSONException ignored) {
            // The server notices missing heartbeats; nothing to do here.
        }
    }

    // ---- sources -----------------------------------------------------------------------------

    @Override
    public void onSegment(File file, long startMs, long durationMs, AudioQuality quality) {
        events.log("audio", startMs, "file", file.getName(), "duration_ms", durationMs, "bytes", file.length(),
                "audio_quality", quality.id, "sample_rate", quality.sampleRate);
    }

    @Override
    public void onMicrophoneBlocked(boolean blocked) {
        microphoneOk = !blocked;
        events.log("microphone", System.currentTimeMillis(), "state", blocked ? "blocked" : "ok");
        if (blocked) {
            notifyProblem(getString(R.string.problem_microphone_blocked));
        } else {
            cancelProblem();
        }
    }

    @Override
    public void onAudioError(String message) {
        microphoneOk = false;
        events.log("microphone", System.currentTimeMillis(), "state", "error", "message", message);
        notifyProblem(message);
    }

    @Override
    public void onMinute(long minuteStartMs, double shakeStdDev, int samples) {
        if (!Settings.enabled(this,"activity")) return;
        events.log("motion", minuteStartMs, "std", round(shakeStdDev, 3), "n", samples);
    }

    @Override
    public void onMovingChanged(boolean moving, long atMs) {
        if (!Settings.enabled(this,"activity")) return;
        events.log("moving", atMs, "moving", moving);
        if (location != null) {
            location.setMoving(moving);
            locationActive = location.isActive();
        }
    }

    @Override
    public void onLocation(Location fix, String reason) {
        if (!Settings.enabled(this,"gps")) return;
        events.log("location", fix.getTime(),
                "lat", round(fix.getLatitude(), 6), "lon", round(fix.getLongitude(), 6),
                "acc", fix.hasAccuracy() ? Math.round(fix.getAccuracy()) : -1,
                "provider", String.valueOf(fix.getProvider()), "reason", reason);
    }

    @Override
    public void onScreen(String state, long atMs) {
        if (!Settings.enabled(this,"activity")) return;
        events.log("screen", atMs, "state", state);
    }

    @Override
    public void onBattery(int percent, boolean charging, int plugged, float temperatureC, long atMs) {
        if (!Settings.enabled(this,"activity")) return;
        events.log("battery", atMs, "percent", percent, "charging", charging, "plugged", plugged, "temp_c", temperatureC);
    }

    @Override
    public void onSteps(long totalSinceBoot, long atMs) {
        if (!Settings.enabled(this,"activity")) return;
        events.log("steps", atMs, "total", totalSinceBoot);
    }

    // ---- notifications -----------------------------------------------------------------------

    private void createChannels() {
        NotificationManager manager = getSystemService(NotificationManager.class);
        NotificationChannel status = new NotificationChannel(CHANNEL_STATUS,
                getString(R.string.channel_status), NotificationManager.IMPORTANCE_MIN);
        status.setShowBadge(false);
        NotificationChannel problem = new NotificationChannel(CHANNEL_PROBLEM,
                getString(R.string.channel_problem), NotificationManager.IMPORTANCE_HIGH);
        manager.createNotificationChannel(status);
        manager.createNotificationChannel(problem);
    }

    private Notification buildStatusNotification(String text) {
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        PendingIntent mark = PendingIntent.getService(this, 1, intent(this, ACTION_MARK),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        return new Notification.Builder(this, CHANNEL_STATUS)
                .setSmallIcon(R.drawable.ic_capture_notification)
                .setContentTitle(getString(R.string.notification_title))
                .setContentText(text)
                .setContentIntent(open)
                .setOngoing(true)
                .setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
                .addAction(new Notification.Action.Builder(null, getString(R.string.action_mark), mark).build())
                .build();
    }

    private void updateStatusNotification(String text) {
        getSystemService(NotificationManager.class).notify(NOTIFICATION_STATUS, buildStatusNotification(text));
    }

    private void notifyProblem(String text) {
        PendingIntent open = PendingIntent.getActivity(this, 2, new Intent(this, MainActivity.class),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        Notification notification = new Notification.Builder(this, CHANNEL_PROBLEM)
                .setSmallIcon(R.drawable.ic_capture_notification)
                .setContentTitle(getString(R.string.problem_title))
                .setContentText(text)
                .setStyle(new Notification.BigTextStyle().bigText(text))
                .setContentIntent(open)
                .setAutoCancel(true)
                .build();
        getSystemService(NotificationManager.class).notify(NOTIFICATION_PROBLEM, notification);
    }

    private void cancelProblem() {
        getSystemService(NotificationManager.class).cancel(NOTIFICATION_PROBLEM);
    }

    private boolean granted(String permission) {
        return checkSelfPermission(permission) == PackageManager.PERMISSION_GRANTED;
    }

    private static double round(double value, int digits) {
        double scale = Math.pow(10, digits);
        return Math.round(value * scale) / scale;
    }
}
