package io.github.petertianbuhan.liferecord;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.ConnectivityManager;
import android.net.NetworkCapabilities;
import android.net.NetworkRequest;
import android.os.BatteryManager;
import android.os.Build;
import java.io.File;
import java.util.concurrent.atomic.AtomicBoolean;
import static android.Manifest.permission.*;

/** One backup owner, even when location and microphone recording are paused. */
public final class AlbumJob extends JobService {
    private static final int JOB = 411;
    private static final AtomicBoolean BUSY = new AtomicBoolean();
    private AtomicBoolean stopped;

    static SharedPreferences state(Context c) {
        return c.getSharedPreferences("album", MODE_PRIVATE);
    }

    static File pairing(Context c) {
        return new File(c.getNoBackupFilesDir(), "album-pair.json");
    }

    static String[] permissions() {
        if (Build.VERSION.SDK_INT < 33) return new String[]{READ_EXTERNAL_STORAGE, ACCESS_MEDIA_LOCATION};
        if (Build.VERSION.SDK_INT < 34) return new String[]{READ_MEDIA_IMAGES, READ_MEDIA_VIDEO, ACCESS_MEDIA_LOCATION};
        return new String[]{READ_MEDIA_IMAGES, READ_MEDIA_VIDEO, ACCESS_MEDIA_LOCATION, READ_MEDIA_VISUAL_USER_SELECTED};
    }

    static boolean allowed(Context c) {
        for (String p : permissions()) {
            if ((Build.VERSION.SDK_INT < 34 || !READ_MEDIA_VISUAL_USER_SELECTED.equals(p))
                    && c.checkSelfPermission(p) != PackageManager.PERMISSION_GRANTED) return false;
        }
        return true;
    }

    static boolean active(Context c) { return state(c).getBoolean("active", false); }
    static boolean busy() { return BUSY.get(); }

    static void enable(Context c, boolean on) {
        SharedPreferences p = state(c);
        JobScheduler jobs = c.getSystemService(JobScheduler.class);
        if (!on) {
            p.edit().putBoolean("active", false).putString("info","已暂停自动备份").apply();
            jobs.cancel(JOB);
            return;
        }
        if (!allowed(c) || !pairing(c).isFile()) return;
        // VPN over Wi-Fi is allowed. Check the live transport again for every chunk.
        NetworkRequest wifi = new NetworkRequest.Builder()
                .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
                .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                .removeCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN).build();
        JobInfo job = new JobInfo.Builder(JOB, new ComponentName(c, AlbumJob.class))
                .setRequiredNetwork(wifi).setRequiresCharging(true).setPersisted(true)
                .setPeriodic(30 * 60_000L).build();
        boolean scheduled = jobs.schedule(job) == JobScheduler.RESULT_SUCCESS;
        p.edit().putBoolean("active", scheduled)
                .putString("info", scheduled ? "等待充电和 Wi-Fi" : "系统调度失败，请重试").apply();
    }

    static void restore(Context c) {
        if (active(c) && c.getSystemService(JobScheduler.class).getPendingJob(JOB) == null) enable(c, true);
    }

    static boolean charging(Context c) {
        return c.getSystemService(BatteryManager.class).isCharging();
    }

    static boolean wifi(NetworkCapabilities caps) {
        return caps != null && caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
                && !caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR);
    }

    static void check(Context c, boolean manual) {
        Context app = c.getApplicationContext();
        if (!manual) {
            if (!active(app) || busy() || !charging(app)) return;
            ConnectivityManager cm = app.getSystemService(ConnectivityManager.class);
            if (!wifi(cm.getNetworkCapabilities(cm.getActiveNetwork()))) return;
        }
        begin(app, manual, new AtomicBoolean(), null);
    }

    private static boolean begin(Context app, boolean manual, AtomicBoolean halt, Runnable done) {
        if (!active(app) || !allowed(app) || !pairing(app).isFile()) return false;
        SharedPreferences p = state(app);
        long now = System.currentTimeMillis();
        if (!manual && !AlbumPolicy.due(now, p.getLong("attempt", 0), p.getBoolean("pending", true))) return false;
        if (!BUSY.compareAndSet(false, true)) return false;
        p.edit().putLong("attempt", now).putBoolean("pending", true).apply();
        new Thread(() -> {
            try {
                new AlbumTransfer(app, p, halt::get, manual).copy();
            } catch (Exception e) {
                if (active(app)) p.edit().putString("info", e instanceof AlbumTransfer.Wait ?
                        e.getMessage() : "稍后重试 · " + e.getClass().getSimpleName()).apply();
            } finally {
                BUSY.set(false);
                if (done != null && !halt.get()) done.run();
            }
        }, "liferecord-album").start();
        return true;
    }

    @Override public boolean onStartJob(JobParameters params) {
        AtomicBoolean token = stopped = new AtomicBoolean();
        return begin(getApplicationContext(), false, token, () -> jobFinished(params, false));
    }

    @Override public boolean onStopJob(JobParameters params) {
        if (stopped != null) stopped.set(true);
        return active(this);
    }
}
