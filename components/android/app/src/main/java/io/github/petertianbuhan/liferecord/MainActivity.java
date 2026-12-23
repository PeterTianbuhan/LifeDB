package io.github.petertianbuhan.liferecord;

import android.Manifest;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.ComponentName;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Insets;
import android.graphics.Typeface;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;
import java.util.Locale;

/**
 * One screen, top to bottom: is it recording, what do you need to do, what went up lately.
 * Built in code (no layout XML, no libraries); colours come from res/values(-night)/colors.xml.
 */
public final class MainActivity extends Activity {
    private static final int MIC_REQUEST = 41;
    private static final int PERMISSION_REQUEST = 1;
    private static final long REFRESH_MS = 1_000L;

    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Runnable refresher = new Runnable() {
        @Override
        public void run() {
            render();
            handler.postDelayed(this, REFRESH_MS);
        }
    };
    private final SimpleDateFormat clock = new SimpleDateFormat("HH:mm", Locale.CHINA);

    private ControlPanel panel;
    private AppUpdates updates;
    private boolean pendingUsage;
    private LinearLayout todoList;
    private LinearLayout uploadList;
    private TextView uploadNext;
    private TextView serverValue;
    private LinearLayout serverEditor;
    private EditText serverField;
    private EditText tokenField;
    private String lastTodoKey = "";
    private String lastUploadKey = "";

    // ---- lifecycle ---------------------------------------------------------------------------

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LinearLayout column = new LinearLayout(this);
        column.setOrientation(LinearLayout.VERTICAL);

        LinearLayout details = new LinearLayout(this);
        details.setOrientation(LinearLayout.VERTICAL);
        details.setVisibility(View.GONE);
        panel = new ControlPanel(this,details);
        column.addView(panel);
        TextView update = pill("检查更新", false);
        update.setTextColor(color(R.color.good));
        update.setBackground(pressable(color(R.color.card), 0, dp(16)));
        column.addView(update, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(48)));
        updates = new AppUpdates(this, update);
        column.addView(details);
        details.addView(sectionTitle(getString(R.string.todo_title)));
        todoList = card();
        details.addView(todoList);
        details.addView(uploadSection());
        details.addView(sectionTitle(getString(R.string.server_title)));
        details.addView(serverCard());
        TextView privacy = text(getString(R.string.privacy_note),12,color(R.color.ink_faint));
        privacy.setPadding(dp(4),dp(20),dp(4),dp(8));
        details.addView(privacy);

        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(color(R.color.paper));
        scroll.setClipToPadding(false);
        scroll.addView(column);
        int side = dp(16);
        scroll.setOnApplyWindowInsetsListener((view, insets) -> {
            Insets bars = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            column.setPadding(side + bars.left, dp(8) + bars.top, side + bars.right, dp(24) + bars.bottom);
            return WindowInsets.CONSUMED;
        });
        setContentView(scroll);
    }

    @Override
    protected void onResume() {
        super.onResume();
        updates.resume();
        if (pendingUsage) {
            pendingUsage=false;
            if(UsageTimeline.granted(this)) enableUsage();
        }
        AlbumJob.restore(this);
        AlbumJob.check(this, false);
        panel.refreshAlbum();
        handler.post(refresher);
        if (Settings.enabled(this,"upload") && Settings.serverConfigured(this)
                && !new PhotoOutbox(PhotoOutbox.directory(Outbox.root(this))).pending().isEmpty()) {
            try {
                PhotoUploadService.start(this);
            } catch (IllegalStateException ignored) {
                // Not allowed to start from the background; the recorder retries on its own loop.
            }
        }
    }


    @Override
    protected void onPause() {
        updates.pause();
        handler.removeCallbacks(refresher);
        super.onPause();
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(requestCode, permissions, results);
        if (requestCode == MIC_REQUEST) {
            if (!granted(Manifest.permission.RECORD_AUDIO)) {
                Settings.setAudioQuality(this, AudioQuality.OFF);
                Toast.makeText(this, "未授权麦克风，声音已关闭", Toast.LENGTH_SHORT).show();
            }
            if (RecorderService.running) startService(RecorderService.intent(this, RecorderService.ACTION_AUDIO));
            render();
            return;
        }
        if (requestCode == ControlPanel.ALBUM_PERMISSIONS) {
            panel.albumAuthorized();
            return;
        }
        if (requestCode == PERMISSION_REQUEST) {
            if (!(Settings.enabled(this,"mic") && granted(Manifest.permission.RECORD_AUDIO))
                    && !(Settings.enabled(this,"gps") && hasLocation())) {
                if (RecorderService.running) toggleRecording();
                Toast.makeText(this, R.string.need_permission, Toast.LENGTH_LONG).show();
                return;
            }
            if(RecorderService.running)restartRecording(); else startRecording();
        }
    }

    // ---- building the screen -----------------------------------------------------------------

    void toggleUsage(){
        if(UsageTimeline.active(this)){
            UsageTimeline.change(this,false);
            render();
            return;
        }
        new android.app.AlertDialog.Builder(this)
            .setTitle("记录应用切换")
            .setMessage("仅保存应用包名、前后台切换时间和锁屏边界。首次读取系统可用的最近 7 天。开启记录上传后，随生活记录发送到你配置的服务器。不会读取页面内容。")
            .setNegativeButton("取消",null)
            .setPositiveButton(UsageTimeline.granted(this)?"开启":"去授权",(d,which)->{
                if(UsageTimeline.granted(this)){enableUsage();return;}
                pendingUsage=true;
                String action=android.provider.Settings.ACTION_USAGE_ACCESS_SETTINGS;
                if(!tryStart(new Intent(action,Uri.parse("package:"+getPackageName()))) && !tryStart(new Intent(action)))
                    pendingUsage=false;
            }).show();
    }
    void enableUsage(){
        UsageTimeline.change(this,true);
        if(RecorderService.running)startService(RecorderService.intent(this,RecorderService.ACTION_USAGE));
        render();
    }

    void mark(){
        if (!RecorderService.running) return;
        startService(RecorderService.intent(this,RecorderService.ACTION_MARK));
        Toast.makeText(this,"已标记此刻",Toast.LENGTH_SHORT).show();
    }

    void selectAudio(AudioQuality quality) {
        if (quality == Settings.audioQuality(this)
                && (quality == AudioQuality.OFF || !RecorderService.running || RecorderService.microphoneOk)) return;
        Settings.setAudioQuality(this, quality);
        if (RecorderService.running) {
            if (quality != AudioQuality.OFF && !granted(Manifest.permission.RECORD_AUDIO)) {
                requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, MIC_REQUEST);
            } else {
                startService(RecorderService.intent(this, RecorderService.ACTION_AUDIO));
            }
        }
        render();
    }

    void change(String key,boolean on){
        Settings.enable(this,key,on);
        if (key.equals("payments") && on && !PaymentNotificationService.accessGranted(this)) {
            requestNotificationAccess();
        }
        applySelection(key);
    }

    void applySelection(String key){
        if (!Settings.enabled(this,"mic") && !Settings.enabled(this,"gps")) {
            if(RecorderService.running)toggleRecording();
        } else if (RecorderService.running && !key.equals("payments")) {
            if(key.equals("upload")){
                startService(RecorderService.intent(this,RecorderService.ACTION_NETWORK));
            }else if ((Settings.enabled(this,"mic")&&!granted(Manifest.permission.RECORD_AUDIO))
                      ||(Settings.enabled(this,"gps")&&!hasLocation())){
                requestAndStart();
            }else restartRecording();
        }
        render();
    }

    private View uploadSection() {
        LinearLayout section = new LinearLayout(this);
        section.setOrientation(LinearLayout.VERTICAL);
        LinearLayout titleRow = new LinearLayout(this);
        titleRow.setGravity(Gravity.CENTER_VERTICAL);
        TextView title = sectionTitle(getString(R.string.upload_title));
        titleRow.addView(title, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        TextView now = link(getString(R.string.action_upload_now));
        now.setPadding(dp(12), dp(24), dp(4), dp(8));
        now.setOnClickListener(v -> {
            if (!Settings.enabled(this,"upload")) {
                Toast.makeText(this,"请先打开自动上传",Toast.LENGTH_SHORT).show();
            } else if (RecorderService.running) {
                startService(RecorderService.intent(this, RecorderService.ACTION_UPLOAD));
                Toast.makeText(this, R.string.upload_started, Toast.LENGTH_SHORT).show();
            } else {
                Toast.makeText(this, R.string.upload_needs_running, Toast.LENGTH_SHORT).show();
            }
        });
        titleRow.addView(now);
        section.addView(titleRow);

        uploadList = card();
        uploadNext = text("", 13, color(R.color.ink_soft));
        section.addView(uploadList);
        return section;
    }

    private View serverCard() {
        LinearLayout card = card();
        LinearLayout row = new LinearLayout(this);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setPadding(dp(16), dp(14), dp(8), dp(14));
        serverValue = text("", 14, color(R.color.ink));
        serverValue.setSingleLine(true);
        serverValue.setEllipsize(android.text.TextUtils.TruncateAt.MIDDLE);
        row.addView(serverValue, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        TextView edit = link(getString(R.string.action_edit));
        edit.setPadding(dp(12), dp(4), dp(8), dp(4));
        edit.setOnClickListener(v -> serverEditor.setVisibility(serverEditor.getVisibility() == View.VISIBLE ? View.GONE : View.VISIBLE));
        row.addView(edit);
        card.addView(row);

        serverEditor = new LinearLayout(this);
        serverEditor.setOrientation(LinearLayout.VERTICAL);
        serverEditor.setPadding(dp(16), 0, dp(16), dp(16));
        serverEditor.setVisibility(View.GONE);
        serverField = field("https://example.com", InputType.TYPE_TEXT_VARIATION_URI);
        serverField.setText(Settings.serverUrl(this));
        serverEditor.addView(serverField);
        tokenField = field(getString(R.string.token_hint), InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        tokenField.setText(Settings.uploadToken(this));
        LinearLayout.LayoutParams tokenParams = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        tokenParams.topMargin = dp(8);
        serverEditor.addView(tokenField, tokenParams);
        TextView save = pill(getString(R.string.action_save_server), true);
        save.setOnClickListener(v -> saveServer());
        LinearLayout.LayoutParams saveParams = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(44));
        saveParams.topMargin = dp(10);
        serverEditor.addView(save, saveParams);
        card.addView(serverEditor);
        return card;
    }

    // ---- rendering ---------------------------------------------------------------------------

    void render() {
        panel.refresh();
        updates.render(panel.expanded());
        if(!panel.expanded())return;
        boolean running = RecorderService.running;
        boolean notices = PaymentNotificationService.accessGranted(this);
        renderTodos(running, notices);
        renderUploads();

        String url = Settings.serverUrl(this);
        serverValue.setText(url.isEmpty() ? getString(R.string.server_none) : url.replaceFirst("^https://", ""));
    }

    private static final class Todo {
        final boolean urgent;
        final String title;
        final String hint;
        final String action;
        final Runnable onAction;
        final String secondAction;
        final Runnable onSecondAction;

        Todo(boolean urgent, String title, String hint, String action, Runnable onAction) {
            this(urgent, title, hint, action, onAction, null, null);
        }

        Todo(boolean urgent, String title, String hint, String action, Runnable onAction,
             String secondAction, Runnable onSecondAction) {
            this.urgent = urgent;
            this.title = title;
            this.hint = hint;
            this.action = action;
            this.onAction = onAction;
            this.secondAction = secondAction;
            this.onSecondAction = onSecondAction;
        }
    }

    private void renderTodos(boolean running, boolean notices) {
        List<Todo> todos = new ArrayList<>();
        if (!running && Settings.wantRunning(this)) {
            todos.add(new Todo(true, getString(R.string.todo_killed), getString(R.string.todo_killed_hint),
                    getString(R.string.action_start), this::toggleRecording));
        }
        if (running && Settings.enabled(this,"mic") && !RecorderService.microphoneOk) {
            todos.add(new Todo(true, getString(R.string.todo_mic), getString(R.string.todo_mic_hint),
                    getString(R.string.action_restart), this::restartRecording));
        }
        int failures = UploadHistory.failuresInARow(this);
        if (Settings.enabled(this,"upload") && failures >= 3) {
            todos.add(new Todo(true, getString(R.string.todo_upload, failures),
                    getString(R.string.todo_upload_hint, RecorderService.lastUploadError.isEmpty() ? "—" : RecorderService.lastUploadError),
                    getString(R.string.action_upload_now), () -> startService(RecorderService.intent(this, RecorderService.ACTION_UPLOAD))));
        }
        if (!Settings.serverConfigured(this)) {
            todos.add(new Todo(true, getString(R.string.todo_server), getString(R.string.todo_server_hint),
                    getString(R.string.action_fill), () -> serverEditor.setVisibility(View.VISIBLE)));
        }
        if (!getSystemService(PowerManager.class).isIgnoringBatteryOptimizations(getPackageName())) {
            todos.add(new Todo(false, getString(R.string.setup_battery), getString(R.string.setup_battery_hint),
                    getString(R.string.action_go), this::requestBatteryExemption));
        }
        if (Settings.enabled(this,"payments") && !notices) {
            todos.add(new Todo(false, getString(R.string.setup_notices), getString(R.string.setup_notices_hint),
                    getString(R.string.action_go), this::requestNotificationAccess));
        }
        if (!Settings.startupConfirmed(this)) {
            todos.add(new Todo(false, getString(R.string.setup_startup), getString(R.string.setup_startup_hint),
                    getString(R.string.action_go), this::openStartupManager,
                    getString(R.string.setup_startup_done), () -> {
                        Settings.setStartupConfirmed(this, true);
                        render();
                    }));
        }

        StringBuilder key = new StringBuilder();
        for (Todo todo : todos) {
            key.append(todo.title).append('|').append(todo.hint).append('\n');
        }
        if (key.toString().equals(lastTodoKey) && todoList.getChildCount() > 0) {
            return; // unchanged; rebuilding would cancel a press in progress
        }
        lastTodoKey = key.toString();
        todoList.removeAllViews();
        if (todos.isEmpty()) {
            todoList.addView(row(circle(color(R.color.good), 8), getString(R.string.todo_none), getString(R.string.todo_none_hint),
                    null, null, null, null, false));
            return;
        }
        for (int i = 0; i < todos.size(); i++) {
            Todo todo = todos.get(i);
            View marker = circle(color(todo.urgent ? R.color.bad : R.color.warn), 8);
            todoList.addView(row(marker, todo.title, todo.hint, todo.action, todo.onAction,
                    todo.secondAction, todo.onSecondAction, i > 0));
        }
    }

    private void renderUploads() {
        List<UploadHistory.Entry> entries = UploadHistory.load(this);
        long next = RecorderService.nextUploadAt;
        if (next < System.currentTimeMillis()) {
            next = (System.currentTimeMillis() / EventLog.HOUR_MS + 1) * EventLog.HOUR_MS + 60_000L;
        }
        String nextLine = !Settings.enabled(this,"upload") ? "自动上传已关闭" : RecorderService.running ? getString(R.string.upload_next, clock.format(new Date(next))) : "";
        StringBuilder key = new StringBuilder(nextLine).append(RecorderService.pendingBatches)
                .append('/').append(RecorderService.waitingForWifi);
        for (UploadHistory.Entry e : entries) {
            key.append(e.batch).append(e.ok).append(e.attempts).append(e.at);
        }
        if (key.toString().equals(lastUploadKey) && uploadList.getChildCount() > 0) {
            return;
        }
        lastUploadKey = key.toString();
        uploadList.removeAllViews();

        String summary = nextLine;
        if (RecorderService.pendingBatches > 0) {
            summary = (summary.isEmpty() ? "" : summary + " · ") + getString(R.string.upload_pending, RecorderService.pendingBatches);
        }
        if (RecorderService.waitingForWifi > 0) {
            summary = (summary.isEmpty() ? "" : summary + " · ") + getString(R.string.upload_waiting_wifi, RecorderService.waitingForWifi);
        }
        if (!summary.isEmpty()) {
            uploadNext.setText(summary);
            uploadNext.setPadding(dp(16), dp(12), dp(16), dp(2));
            if (uploadNext.getParent() != null) {
                ((ViewGroup) uploadNext.getParent()).removeView(uploadNext);
            }
            uploadList.addView(uploadNext);
        }
        if (entries.isEmpty()) {
            uploadList.addView(row(circle(color(R.color.ink_faint), 8), getString(R.string.upload_never),
                    getString(R.string.upload_never_hint), null, null, null, null, false));
            return;
        }
        int shown = Math.min(entries.size(), 6);
        for (int i = 0; i < shown; i++) {
            UploadHistory.Entry e = entries.get(i);
            String title;
            String detail;
            if (e.ok) {
                title = hourRange(e) + getString(R.string.upload_ok_suffix);
                detail = contents(e);
            } else {
                title = hourRange(e) + getString(R.string.upload_failed_suffix);
                detail = getString(R.string.upload_failed_detail, e.error, e.attempts);
            }
            View marker = mark(e.ok);
            LinearLayout entryRow = row(marker, title, detail, null, null, null, null, i > 0 || !summary.isEmpty());
            TextView when = text(clock.format(new Date(e.at)), 13, color(R.color.ink_faint));
            when.setPadding(dp(8), 0, 0, 0);
            entryRow.addView(when);
            uploadList.addView(entryRow);
        }
    }

    private String hourRange(UploadHistory.Entry e) {
        if (e.firstHourMs < 0) {
            if (e.audioFromMs < 0) {
                return getString(R.string.upload_audio_only);
            }
            return getString(R.string.upload_audio_range, clock.format(new Date(e.audioFromMs)),
                    clock.format(new Date(e.audioToMs + 5 * 60_000L)));
        }
        String from = clock.format(new Date(e.firstHourMs));
        String to = clock.format(new Date(e.lastHourMs + EventLog.HOUR_MS));
        return from + "–" + to;
    }

    private String contents(UploadHistory.Entry e) {
        List<String> parts = new ArrayList<>();
        parts.add(e.audioFiles > 0 ? getString(R.string.upload_audio, e.audioFiles) : getString(R.string.upload_no_audio));
        if (e.locations > 0) {
            parts.add(getString(R.string.upload_locations, e.locations));
        }
        if (e.payments > 0) {
            parts.add(getString(R.string.upload_payments, e.payments));
        }
        if (e.marks > 0) {
            parts.add(getString(R.string.upload_marks, e.marks));
        }
        parts.add(size(e.bytes));
        return String.join(" · ", parts);
    }

    // ---- actions -----------------------------------------------------------------------------

    void toggleRecording() {
        if (RecorderService.running) {
            startService(RecorderService.intent(this, RecorderService.ACTION_STOP));
            handler.postDelayed(this::render, 500L);
            return;
        }
        requestAndStart();
    }

    private void requestAndStart() {
        if(!Settings.enabled(this,"mic") && !Settings.enabled(this,"gps")){
            Toast.makeText(this,"请先开启位置或声音",Toast.LENGTH_SHORT).show();
            return;
        }
        List<String> wanted = new ArrayList<>();
        if(Settings.enabled(this,"mic"))wanted.add(Manifest.permission.RECORD_AUDIO);
        if(Settings.enabled(this,"gps")){
            wanted.add(Manifest.permission.ACCESS_FINE_LOCATION);
            wanted.add(Manifest.permission.ACCESS_COARSE_LOCATION);
        }
        if(Settings.enabled(this,"activity"))wanted.add(Manifest.permission.ACTIVITY_RECOGNITION);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            wanted.add(Manifest.permission.POST_NOTIFICATIONS);
        }
        List<String> missing = new ArrayList<>();
        for (String permission : wanted) {
            if (!granted(permission)) {
                missing.add(permission);
            }
        }
        if (!missing.isEmpty()) {
            requestPermissions(missing.toArray(new String[0]), PERMISSION_REQUEST);
            return;
        }
        startRecording();
    }

    private void restartRecording() {
        startForegroundService(RecorderService.intent(this, RecorderService.ACTION_APPLY));
        handler.postDelayed(this::render,500L);
    }

    void resumeAfterUpdate() {
        if (!Settings.wantRunning(this) || RecorderService.running) return;
        if ((Settings.enabled(this, "mic") && !granted(Manifest.permission.RECORD_AUDIO))
                || (Settings.enabled(this, "gps") && !hasLocation())) return;
        if (Settings.enabled(this, "mic") || Settings.enabled(this, "gps")) startRecording();
    }

    private void startRecording() {
        startForegroundService(RecorderService.intent(this, RecorderService.ACTION_START));
        handler.postDelayed(this::render, 500L);
    }

    private void saveServer() {
        String url = serverField.getText().toString().trim();
        if (!url.startsWith("https://")) {
            Toast.makeText(this, R.string.server_needs_https, Toast.LENGTH_LONG).show();
            return;
        }
        Settings.saveServer(this, url, tokenField.getText().toString());
        serverEditor.setVisibility(View.GONE);
        Toast.makeText(this, R.string.server_saved, Toast.LENGTH_SHORT).show();
        render();
    }

    private void requestBatteryExemption() {
        if (!tryStart(new Intent(android.provider.Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                Uri.parse("package:" + getPackageName())))) {
            tryStart(new Intent(android.provider.Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS));
        }
    }

    private void requestNotificationAccess() {
        Toast.makeText(this, R.string.notice_access_hint, Toast.LENGTH_LONG).show();
        Intent detail = new Intent(android.provider.Settings.ACTION_NOTIFICATION_LISTENER_DETAIL_SETTINGS)
                .putExtra(android.provider.Settings.EXTRA_NOTIFICATION_LISTENER_COMPONENT_NAME,
                        new ComponentName(this, PaymentNotificationService.class).flattenToString());
        if (!tryStart(detail)) {
            tryStart(new Intent(android.provider.Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS));
        }
    }

    /**
     * Honor/Huawei hide "应用启动管理" in their system manager, and the screen has moved between
     * versions. Try the known screens, then fall back to the app's settings page with directions.
     */
    private void openStartupManager() {
        String[][] candidates = {
                {"com.hihonor.systemmanager", "com.hihonor.systemmanager.startupmgr.ui.StartupNormalAppListActivity"},
                {"com.hihonor.systemmanager", "com.hihonor.systemmanager.appcontrol.activity.StartupAppControlActivity"},
                {"com.huawei.systemmanager", "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity"},
                {"com.huawei.systemmanager", "com.huawei.systemmanager.appcontrol.activity.StartupAppControlActivity"},
        };
        for (String[] candidate : candidates) {
            if (tryStart(new Intent().setComponent(new ComponentName(candidate[0], candidate[1])))) {
                Toast.makeText(this, R.string.startup_found, Toast.LENGTH_LONG).show();
                return;
            }
        }
        Toast.makeText(this, R.string.startup_fallback, Toast.LENGTH_LONG).show();
        tryStart(new Intent(android.provider.Settings.ACTION_SETTINGS));
    }

    private boolean tryStart(Intent intent) {
        try {
            startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
            return true;
        } catch (ActivityNotFoundException | SecurityException error) {
            return false;
        }
    }

    // ---- small view helpers ------------------------------------------------------------------

    private LinearLayout card() {
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackground(rounded(color(R.color.card), color(R.color.card_line), dp(20)));
        card.setLayoutParams(new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        return card;
    }

    private TextView sectionTitle(String value) {
        TextView title = text(value, 14, color(R.color.ink_soft));
        title.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        title.setPadding(dp(4), dp(24), dp(4), dp(8));
        return title;
    }

    /** A list row: marker, title and hint, optional buttons on the right. */
    private LinearLayout row(View marker, String title, String hint, String action, Runnable onAction,
                             String secondAction, Runnable onSecondAction, boolean divider) {
        LinearLayout row = new LinearLayout(this);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setPadding(dp(16), dp(14), dp(14), dp(14));
        if (divider) {
            row.setBackground(topRule());
        }
        FrameLayout markerBox = new FrameLayout(this);
        ViewGroup.LayoutParams own = marker.getLayoutParams();
        markerBox.addView(marker, new FrameLayout.LayoutParams(own.width, own.height, Gravity.CENTER));
        row.addView(markerBox, new LinearLayout.LayoutParams(dp(22), dp(22)));

        LinearLayout words = new LinearLayout(this);
        words.setOrientation(LinearLayout.VERTICAL);
        words.setPadding(dp(10), 0, dp(8), 0);
        words.addView(text(title, 15, color(R.color.ink)));
        if (hint != null && !hint.isEmpty()) {
            TextView hintView = text(hint, 13, color(R.color.ink_soft));
            hintView.setPadding(0, dp(2), 0, 0);
            words.addView(hintView);
        }
        row.addView(words, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        if (secondAction != null) {
            TextView second = link(secondAction);
            second.setTextColor(color(R.color.ink_soft));
            second.setPadding(dp(6), dp(8), dp(10), dp(8));
            second.setOnClickListener(v -> onSecondAction.run());
            row.addView(second);
        }
        if (action != null) {
            TextView button = pill(action, false);
            button.setPadding(dp(14), 0, dp(14), 0);
            button.setOnClickListener(v -> onAction.run());
            row.addView(button, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(34)));
        }
        return row;
    }

    private View mark(boolean ok) {
        TextView mark = text(ok ? "✓" : "!", 12, color(ok ? R.color.good : R.color.bad));
        mark.setGravity(Gravity.CENTER);
        mark.setTypeface(Typeface.DEFAULT_BOLD);
        GradientDrawable wash = new GradientDrawable();
        wash.setShape(GradientDrawable.OVAL);
        wash.setColor(color(ok ? R.color.good_wash : R.color.bad_wash));
        mark.setBackground(wash);
        mark.setLayoutParams(new FrameLayout.LayoutParams(dp(20), dp(20)));
        return mark;
    }

    private TextView pill(String label, boolean large) {
        TextView pill = text(label, large ? 16 : 13, color(R.color.ink));
        pill.setGravity(Gravity.CENTER);
        pill.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        pill.setBackground(pressable(color(R.color.field), 0, dp(999)));
        return pill;
    }

    private TextView link(String label) {
        TextView link = text(label, 14, color(R.color.good));
        link.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        link.setBackground(new RippleDrawable(ColorStateList.valueOf(color(R.color.ripple)), null, null));
        return link;
    }

    private EditText field(String hint, int inputType) {
        EditText field = new EditText(this);
        field.setHint(hint);
        field.setInputType(inputType);
        field.setTextSize(14);
        field.setSingleLine(true);
        field.setTextColor(color(R.color.ink));
        field.setHintTextColor(color(R.color.ink_faint));
        field.setBackground(rounded(color(R.color.field), 0, dp(12)));
        field.setPadding(dp(14), dp(12), dp(14), dp(12));
        return field;
    }

    private View circle(int fill, int sizeDp) {
        View circle = new View(this);
        GradientDrawable shape = new GradientDrawable();
        shape.setShape(GradientDrawable.OVAL);
        shape.setColor(fill);
        circle.setBackground(shape);
        circle.setLayoutParams(new LinearLayout.LayoutParams(dp(sizeDp), dp(sizeDp)));
        return circle;
    }

    private Drawable topRule() {
        GradientDrawable line = new GradientDrawable();
        line.setColor(0);
        android.graphics.drawable.LayerDrawable layers = new android.graphics.drawable.LayerDrawable(new Drawable[]{
                new android.graphics.drawable.ColorDrawable(color(R.color.card_line)), line});
        layers.setLayerHeight(0, dp(1));
        layers.setLayerInsetLeft(0, dp(16));
        layers.setLayerInsetRight(0, dp(16));
        return layers;
    }

    private static GradientDrawable rounded(int fill, int stroke, int radius) {
        GradientDrawable shape = new GradientDrawable();
        shape.setColor(fill);
        shape.setCornerRadius(radius);
        if (stroke != 0) {
            shape.setStroke(1, stroke);
        }
        return shape;
    }

    private Drawable pressable(int fill, int stroke, int radius) {
        GradientDrawable mask = rounded(0xFF000000, 0, radius);
        return new RippleDrawable(ColorStateList.valueOf(color(R.color.ripple)), rounded(fill, stroke, radius), mask);
    }

    private TextView text(String value, int sizeSp, int textColor) {
        TextView view = new TextView(this);
        view.setText(value);
        view.setTextSize(sizeSp);
        view.setTextColor(textColor);
        view.setLineSpacing(0f, 1.2f);
        return view;
    }

    private String duration(long minutes) {
        return minutes >= 60 ? getString(R.string.duration_hours_minutes, (int) (minutes / 60), (int) (minutes % 60))
                : getString(R.string.duration_minutes, (int) minutes);
    }

    private static String size(long bytes) {
        if (bytes >= 1024 * 1024) {
            return String.format(Locale.CHINA, "%.1f MB", bytes / 1048576.0);
        }
        return String.format(Locale.CHINA, "%d KB", Math.max(1, bytes / 1024));
    }

    private int color(int res) {
        return getColor(res);
    }

    private boolean granted(String permission) {
        return checkSelfPermission(permission) == PackageManager.PERMISSION_GRANTED;
    }

    boolean hasLocation() {
        return granted(Manifest.permission.ACCESS_FINE_LOCATION) || granted(Manifest.permission.ACCESS_COARSE_LOCATION);
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
