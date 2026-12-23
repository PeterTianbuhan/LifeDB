package io.github.petertianbuhan.liferecord;

import android.app.AlertDialog;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.net.Uri;
import android.view.View;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Checking a release never pauses recording. Installation starts only from a visible screen. */
final class AppUpdates {
    private static final int NOTICE = 2401;
    private static final String CHANNEL = "app-updates";
    private static final ExecutorService IO = Executors.newSingleThreadExecutor();
    private final MainActivity activity;
    private final TextView button;
    private boolean visible;
    private boolean busy;
    private UpdateFile awaitingPermission;

    AppUpdates(MainActivity activity, TextView button) {
        this.activity = activity;
        this.button = button;
        button.setOnClickListener(v -> check());
    }

    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences("app-updates", Context.MODE_PRIVATE);
    }

    private static UpdateFile parse(JSONObject data) throws JSONException {
        return new UpdateFile(data.getString("version_name"), data.getInt("version_code"),
                data.getLong("size"), data.getString("sha256"));
    }

    // Piggyback on the existing 10-minute heartbeat. No scheduler and no unattended downloads.
    static void heartbeat(Context context, String reply) {
        try {
            JSONObject body = new JSONObject(reply);
            if (!body.optBoolean("ok")) return;
            UpdateFile next = body.has("update") ? parse(body.getJSONObject("update")) : null;
            if (next == null || next.code <= BuildConfig.VERSION_CODE) {
                clearNotice(context);
                return;
            }
            remember(context, next);
            SharedPreferences p = prefs(context);
            NotificationManager manager = context.getSystemService(NotificationManager.class);
            if (!manager.areNotificationsEnabled() || p.getInt("notified", 0) >= next.code) return;
            manager.createNotificationChannel(new NotificationChannel(CHANNEL, "版本更新",
                    NotificationManager.IMPORTANCE_DEFAULT));
            Intent open = new Intent(context, MainActivity.class)
                    .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            PendingIntent tap = PendingIntent.getActivity(context, NOTICE, open, PendingIntent.FLAG_IMMUTABLE);
            manager.notify(NOTICE, new Notification.Builder(context, CHANNEL)
                    .setSmallIcon(R.drawable.ic_capture_notification)
                    .setContentTitle("生活记录 " + next.name + " 可更新")
                    .setContentText("打开后点「下载更新」").setAutoCancel(true).setContentIntent(tap).build());
            p.edit().putInt("notified", next.code).apply();
        } catch (JSONException | RuntimeException ignored) {
            // The server accepted the heartbeat. A bad update hint must not interrupt the recorder.
        }
    }

    private static void remember(Context context, UpdateFile next) {
        prefs(context).edit().putInt("available", next.code).putString("name", next.name).apply();
    }

    private static void clearNotice(Context context) {
        if (!prefs(context).contains("available")) return;
        prefs(context).edit().remove("available").remove("name").apply();
        context.getSystemService(NotificationManager.class).cancel(NOTICE);
    }

    void render(boolean expanded) {
        SharedPreferences p = prefs(activity);
        boolean newer = p.getInt("available", 0) > BuildConfig.VERSION_CODE;
        button.setVisibility(expanded || newer || busy ? View.VISIBLE : View.GONE);
        if (!busy) {
            String label = newer ? "下载更新  ·  " + p.getString("name", "")
                                 : "检查更新  ·  当前 " + BuildConfig.VERSION_NAME;
            if (!label.contentEquals(button.getText())) button.setText(label);
        }
    }

    void pause() { visible = false; }

    void resume() {
        visible = true;
        SharedPreferences p = prefs(activity);
        boolean upgraded = p.getInt("opened", 0) < BuildConfig.VERSION_CODE;
        if (upgraded) {
            p.edit().putInt("opened", BuildConfig.VERSION_CODE).apply();
            if (p.getInt("available", 0) <= BuildConfig.VERSION_CODE) clearNotice(activity);
            IO.execute(() -> cleanup(activity.getCacheDir(), null));
        }
        if (upgraded || p.getBoolean("installing", false)) {
            p.edit().remove("installing").apply();
            activity.resumeAfterUpdate();
        }
        if (awaitingPermission != null) {
            UpdateFile update = awaitingPermission;
            awaitingPermission = null;
            if (activity.getPackageManager().canRequestPackageInstalls()) download(update);
            else hint("未允许安装，原版本可以继续使用");
        }
    }

    private void hint(String text) {
        if (visible) Toast.makeText(activity, text, Toast.LENGTH_LONG).show();
    }

    private void working(String text) {
        busy = text != null;
        button.setEnabled(!busy);
        if (busy) button.setText(text);
        activity.render();
    }

    private void check() {
        if (busy || !visible) return;
        if (!Settings.serverConfigured(activity)) {
            hint("请先在设置中填写服务器地址和上传凭据");
            return;
        }
        working("正在检查更新…");
        IO.execute(() -> {
            try {
                UpdateFile next = parse(new JSONObject(client().latestVersion()));
                activity.runOnUiThread(() -> {
                    working(null);
                    if (next.code <= BuildConfig.VERSION_CODE) {
                        clearNotice(activity);
                        hint("已是最新版本");
                        return;
                    }
                    remember(activity, next);
                    if (!visible) return;
                    new AlertDialog.Builder(activity).setTitle("更新到 " + next.name)
                            .setMessage(String.format(Locale.CHINA,
                                    "下载 %.1f MB。安装会短暂停录，完成后请点「打开」恢复记录。", next.size / 1048576.0))
                            .setNegativeButton("稍后", null)
                            .setPositiveButton("下载并安装", (dialog, which) -> request(next)).show();
                });
            } catch (Exception error) {
                failed(error);
            }
        });
    }

    private Uploader client() {
        return new Uploader(Settings.serverUrl(activity), Settings.uploadToken(activity));
    }

    private void request(UpdateFile update) {
        if (!visible) return;
        if (activity.getPackageManager().canRequestPackageInstalls()) {
            download(update);
            return;
        }
        awaitingPermission = update;
        try {
            activity.startActivity(new Intent(android.provider.Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.parse("package:" + activity.getPackageName())));
        } catch (RuntimeException error) {
            awaitingPermission = null;
            hint("请在系统设置中允许「生活记录」安装应用");
        }
    }

    private void failed(Exception error) {
        activity.runOnUiThread(() -> {
            working(null);
            if (error instanceof SecurityException) hint("签名、包名或版本不符，已停止更新。请勿卸载。");
            else if (error instanceof Uploader.HttpError && ((Uploader.HttpError) error).code == 401)
                hint("请检查服务器地址和上传凭据");
            else hint("更新失败，请稍后重试。当前版本仍可正常使用。");
        });
    }

    private static void cleanup(File directory, File keep) {
        File[] files = directory.listFiles();
        if (files == null) return;
        for (File f : files) {
            if (f.getName().matches("update-([a-f0-9]{64}\\.apk|[0-9]+\\.part)") && !f.equals(keep)) f.delete();
        }
    }

    private static Signature signer(PackageInfo info) {
        if (info == null || info.signingInfo == null) return null;
        Signature[] all = info.signingInfo.getApkContentsSigners();
        return all != null && all.length == 1 ? all[0] : null;
    }

    @SuppressWarnings("deprecation")
    private void verify(UpdateFile next, File file) throws PackageManager.NameNotFoundException {
        PackageManager pm = activity.getPackageManager();
        PackageInfo current = pm.getPackageInfo(activity.getPackageName(), PackageManager.GET_SIGNING_CERTIFICATES);
        PackageInfo candidate = pm.getPackageArchiveInfo(file.getAbsolutePath(), PackageManager.GET_SIGNING_CERTIFICATES);
        Signature expected = signer(current);
        if (candidate == null || !next.matches(candidate.packageName, activity.getPackageName(), candidate.versionName,
                candidate.getLongVersionCode(), current.getLongVersionCode(),
                expected != null && expected.equals(signer(candidate)))) throw new SecurityException();
    }

    private void download(UpdateFile next) {
        working("正在下载并校验…");
        IO.execute(() -> {
            File temp = null;
            try {
                temp = File.createTempFile("update-", ".part", activity.getCacheDir());
                client().download(next, temp);
                verify(next, temp);
                File apk = InstallProvider.file(activity, next.sha);
                if (!temp.renameTo(apk)) throw new IOException("Could not install APK");
                cleanup(activity.getCacheDir(), apk);
                activity.runOnUiThread(() -> {
                    working(null);
                    if (visible) install(next);
                });
            } catch (Exception error) {
                failed(error);
            } finally {
                if (temp != null) temp.delete();
            }
        });
    }

    private void install(UpdateFile next) {
        // Give the recorder a chance to finish the AAC segment before Android replaces the package.
        if (RecorderService.running) {
            prefs(activity).edit().putBoolean("installing", true).apply();
            activity.stopService(new Intent(activity, RecorderService.class));
        }
        launchWhenStopped(next, 40);
    }

    private void launchWhenStopped(UpdateFile next, int attempts) {
        if (!visible) return;
        if (RecorderService.running) {
            if (attempts > 0) button.postDelayed(() -> launchWhenStopped(next, attempts - 1), 100);
            else hint("记录还在收尾，请稍后重试");
            return;
        }
        try {
            Intent install = new Intent(Intent.ACTION_VIEW)
                    .setDataAndType(InstallProvider.uri(activity, next.sha), InstallProvider.MIME)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            activity.startActivity(install);
        } catch (RuntimeException unavailable) {
            prefs(activity).edit().remove("installing").apply();
            activity.resumeAfterUpdate();
            hint("无法打开系统安装器");
        }
    }
}
