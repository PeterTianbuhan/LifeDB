package io.github.petertianbuhan.liferecord;

import android.app.AlertDialog;
import android.content.Context;
import android.content.res.ColorStateList;
import android.graphics.*;
import android.graphics.drawable.*;
import android.view.*;
import android.widget.*;
import java.util.*;

final class ControlPanel extends LinearLayout {
    private final MainActivity host;
    private final TextView date,headline,subtitle,toggle,mark,more,footer;
    private final String[] keys={"gps","mic","activity","payments","upload"};
    private final String[] labels={"位置","声音","活动与屏幕","付款通知","记录上传","相册备份","应用使用"};
    private final View signal;
    private final java.text.SimpleDateFormat calendar = new java.text.SimpleDateFormat("M月d日  EEE", Locale.CHINA);
    private final TextView[] hints=new TextView[labels.length];
    private final Flip[] flips=new Flip[labels.length];
    private final RadioGroup qualityRow;
    private final int ink,muted,card;
    private boolean expanded;

    ControlPanel(MainActivity a, View details) {
        super(a);
        host = a;
        setOrientation(VERTICAL);
        ink = a.getColor(R.color.ink);
        muted = a.getColor(R.color.ink_soft);
        card = a.getColor(R.color.card);
        LinearLayout top = line();
        top.addView(txt("生活记录", 26, ink, true), new LayoutParams(0, -2, 1));
        date = txt("", 13, muted, false);
        top.addView(date);
        top.setPadding(d(3), d(9), d(3), d(14));
        addView(top);

        LinearLayout recorder = group(0);
        FrameLayout art = new FrameLayout(a);
        Valley valley = new Valley(a);
        art.addView(valley, new FrameLayout.LayoutParams(-1, -1));
        LinearLayout contents = new LinearLayout(a);
        contents.setOrientation(VERTICAL);
        contents.setPadding(d(18), d(14), d(15), d(14));
        LinearLayout status = line();
        signal = new View(a);
        status.addView(signal, new LayoutParams(d(7), d(7)));
        headline = txt("", 13, valley.night ? 0xffd2e8ff : 0xff1d4850, true);
        headline.setPadding(d(7), 0, 0, 0);
        status.addView(headline);
        contents.addView(status);
        subtitle = txt("", 36, valley.night ? Color.WHITE : 0xff103640, true);
        subtitle.setTypeface(Typeface.create("sans-serif", Typeface.NORMAL));
        subtitle.setFontFeatureSettings("tnum");
        subtitle.setLetterSpacing(-0.02f);
        subtitle.setIncludeFontPadding(false);
        subtitle.setAutoSizeTextTypeUniformWithConfiguration(23, 36, 1, android.util.TypedValue.COMPLEX_UNIT_SP);
        subtitle.setMaxLines(1);
        contents.addView(subtitle, new LayoutParams(-1, d(48)));

        LinearLayout buttons = line();
        toggle = button("", 0xf9ffffff, 0xff123e45);
        toggle.setOnClickListener(v -> host.toggleRecording());
        mark = button("标记此刻", 0xc1204951, Color.WHITE);
        mark.setOnClickListener(v -> host.mark());
        buttons.addView(toggle, new LayoutParams(d(98),d(40)));
        LayoutParams mp = new LayoutParams(d(98),d(40));
        mp.leftMargin = d(9);
        buttons.addView(mark, mp);
        contents.addView(new View(a), new LayoutParams(1,0,1));
        contents.addView(buttons);
        art.addView(contents, new FrameLayout.LayoutParams(-1,-1));
        recorder.addView(art, new LayoutParams(-1, d(155)));

        LinearLayout sound = line();
        sound.setPadding(d(16),0,d(13),0);
        sound.addView(icon(1), new LayoutParams(d(23),d(23)));
        LinearLayout audioInfo = new LinearLayout(a);
        audioInfo.setOrientation(VERTICAL);
        audioInfo.setPadding(d(10),0,d(3),0);
        audioInfo.addView(txt("录音", 16, ink, true));
        hints[1] = txt("",11,muted,false);
        hints[1].setMaxLines(1);
        hints[1].setAutoSizeTextTypeUniformWithConfiguration(8,11,1,android.util.TypedValue.COMPLEX_UNIT_SP);
        audioInfo.addView(hints[1], new LayoutParams(-1, d(20)));
        sound.addView(audioInfo,new LayoutParams(d(80),-2));
        qualityRow = audioSelector();
        sound.addView(qualityRow, new LayoutParams(0,d(42),1));
        recorder.addView(sound,new LayoutParams(-1, d(68)));

        LinearLayout capture = group(13);
        for (int id : new int[]{0,2,6,3}) addSetting(capture, id);
        LinearLayout delivery = group(13);
        for (int id : new int[]{4,5}) addSetting(delivery, id);
        footer = txt("", 13, muted, false);
        footer.setPadding(d(10),d(9),d(8),0);
        addView(footer);
        more = button("上传记录与设置  ⌄",Color.TRANSPARENT,a.getColor(R.color.good));
        more.setAutoSizeTextTypeUniformWithConfiguration(10,14,1,android.util.TypedValue.COMPLEX_UNIT_SP);
        more.setOnClickListener(v -> {
            expanded = !expanded;
            details.setVisibility(expanded ? VISIBLE : GONE);
            more.setText(expanded ? "收起设置  ⌃" : "上传记录与设置  ⌄");
            host.render();
            if (expanded) post(() -> more.requestRectangleOnScreen(new Rect(0,0,more.getWidth(),d(420))));
        });
        LayoutParams link = new LayoutParams(-1,d(48));
        link.topMargin = d(5);
        addView(more,link);
    }

    private LinearLayout group(int spacing) {
        LinearLayout section = new LinearLayout(host);
        section.setOrientation(VERTICAL);
        section.setBackground(bg(card, 21));
        section.setClipToOutline(true);
        LayoutParams layout = new LayoutParams(-1,-2);
        layout.topMargin = d(spacing);
        addView(section,layout);
        return section;
    }

    private void addSetting(LinearLayout section, int id) {
        if (section.getChildCount() > 0) {
            View line = new View(host);
            line.setBackgroundColor(host.getColor(R.color.card_line));
            LayoutParams divider = new LayoutParams(-1, Math.max(1, d(1)/2));
            divider.leftMargin = d(49);
            divider.rightMargin = d(16);
            section.addView(line, divider);
        }
        LinearLayout row = line();
        row.setPadding(d(16),0,d(6),0);
        row.addView(icon(id), new LayoutParams(d(23), d(23)));
        TextView label = txt(labels[id], 15, ink, false);
        label.setPadding(d(10),0,d(6),0);
        row.addView(label);
        TextView hint = hints[id] = txt("",13,muted,false);
        hint.setGravity(Gravity.END | Gravity.CENTER_VERTICAL);
        hint.setMaxLines(2);
        hint.setEllipsize(android.text.TextUtils.TruncateAt.END);
        row.addView(hint, new LayoutParams(0, -1, 1));
        Flip sw = flips[id] = new Flip(host);
        sw.setContentDescription(labels[id]+"开关");
        sw.setOnClickListener(v -> {
            if (id == 6) host.toggleUsage();
            else if (id == 5) toggleAlbum();
            else host.change(keys[id], !Settings.enabled(host, keys[id]));
        });
        row.addView(sw, new LayoutParams(d(62), d(53)));
        row.setOnClickListener(v -> {
            if (id == 0) chooseInterval();
            else if (id == 5) openAlbum();
            else sw.performClick();
        });
        row.setBackground(new RippleDrawable(ColorStateList.valueOf(host.getColor(R.color.ripple)),null,null));
        section.addView(row);
    }
    static final int ALBUM_PERMISSIONS = 23;
    private AlertDialog albumDialog;
    private TextView detail;
    private ProgressBar progress;

    void toggleAlbum() {
        if (AlbumJob.active(host) && AlbumJob.allowed(host)) {
            AlbumJob.enable(host, false);
            refreshAlbum();
        } else {
            startAlbum(false);
        }
    }

    private boolean manualRequest;
    private void startAlbum(boolean manual) {
        if (!AlbumJob.pairing(host).isFile()) {
            Toast.makeText(host, "尚未与备份设备配对", Toast.LENGTH_SHORT).show();
            return;
        }
        if (!AlbumJob.allowed(host)) {
            manualRequest = manual;
            host.requestPermissions(AlbumJob.permissions(), ALBUM_PERMISSIONS);
            return;
        }
        if (!AlbumJob.active(host)) AlbumJob.enable(host, true);
        AlbumJob.check(host, manual);
        refreshAlbum();
    }

    void albumAuthorized() {
        if (AlbumJob.allowed(host)) startAlbum(manualRequest);
        else Toast.makeText(host, "备份原件需要完整的照片和视频访问权限", Toast.LENGTH_LONG).show();
        refreshAlbum();
    }

    void openAlbum() {
        LinearLayout body = new LinearLayout(host);
        body.setOrientation(VERTICAL);
        body.setPadding(d(24), d(15), d(24), d(4));
        detail = txt("", 15, ink, false);
        detail.setLineSpacing(d(3), 1f);
        body.addView(detail);
        progress = new ProgressBar(host, null, android.R.attr.progressBarStyleHorizontal);
        progress.setProgressTintList(ColorStateList.valueOf(host.getColor(R.color.good)));
        body.addView(progress, new LayoutParams(-1, d(26)));
        TextView note = txt("充电并连接 Wi-Fi 时自动备份照片和视频。优先发送到备份设备，连不上时加密中转。两边独立保留原件，删除不会同步。", 14, muted, false);
        note.setLineSpacing(d(3), 1f);
        note.setPadding(0, d(8), 0, 0);
        body.addView(note);
        albumDialog = new AlertDialog.Builder(host).setTitle("相册备份").setView(body)
                .setPositiveButton("立即备份", null).setNegativeButton("返回", null).show();
        albumDialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> startAlbum(true));
        refreshAlbum();
    }

    void refreshAlbum() {
        android.content.SharedPreferences p = AlbumJob.state(host);
        boolean paired = AlbumJob.pairing(host).isFile();
        boolean ready = paired && AlbumJob.allowed(host);
        boolean active = ready && AlbumJob.active(host);
        int n = p.getInt("verified", -1), total = p.getInt("total", -1);
        String summary = AlbumPolicy.summary(n, total);
        String info = p.getString("info", "等待充电和 Wi-Fi");
        String state = !paired ? "尚未配对" : !ready ? "待授权" :
                !active ? "已暂停" : AlbumJob.busy() ? info : summary;
        flips[5].set(active);
        hints[5].setText(host.getString(R.string.settings_hint, state));
        if (albumDialog == null || !albumDialog.isShowing()) return;
        long last = p.getLong("last_check", 0);
        String route = p.getString("route", "");
        String when = last == 0 ? "" : "\n上次核对  " +
                android.text.format.DateFormat.format("MM-dd HH:mm", last) + " · " + route;
        detail.setText(host.getString(R.string.album_state, ready ? summary : state, !paired ? "请先配置电脑接收端" :
                !ready ? "需要访问所有照片、视频和原始拍摄位置" : !active ? "自动备份已暂停" : info, when));
        progress.setMax(Math.max(1,total));
        progress.setProgress(Math.max(n,0));
        progress.setVisibility(total>0 ? VISIBLE : GONE);
        Button go = albumDialog.getButton(AlertDialog.BUTTON_POSITIVE);
        go.setEnabled(paired && !AlbumJob.busy());
        go.setText(!ready ? "授权并开启" : !active ? "开启并备份" : AlbumJob.busy() ? "备份中" : "立即备份");
    }

    private RadioGroup audioSelector() {
        RadioGroup group = new RadioGroup(host);
        group.setOrientation(HORIZONTAL);
        group.setBackground(bg(host.getColor(R.color.field), 13));
        group.setPadding(d(3), d(3), d(3), d(3));
        for (AudioQuality quality : AudioQuality.values()) {
            RadioButton option = new RadioButton(host);
            option.setId(View.generateViewId());
            option.setTag(quality);
            option.setText(quality.label);
            option.setTextSize(14);
            option.setAutoSizeTextTypeUniformWithConfiguration(10,14,1,android.util.TypedValue.COMPLEX_UNIT_SP);
            option.setMaxLines(1);
            option.setGravity(Gravity.CENTER);
            option.setMinWidth(0);
            option.setMinHeight(0);
            option.setButtonDrawable((Drawable) null);
            option.setPadding(d(3), 0, d(3), 0);
            option.setTextColor(new ColorStateList(new int[][]{
                    new int[]{android.R.attr.state_checked}, new int[0]}, new int[]{
                    quality == AudioQuality.OFF ? ink : host.getColor(R.color.card), muted}));
            StateListDrawable fill = new StateListDrawable();
            fill.addState(new int[]{android.R.attr.state_checked}, bg(quality == AudioQuality.OFF ? card : host.getColor(R.color.good), 10));
            fill.addState(new int[0], new ColorDrawable(Color.TRANSPARENT));
            option.setBackground(new RippleDrawable(ColorStateList.valueOf(host.getColor(R.color.ripple)),
                    fill, bg(Color.WHITE, 10)));
            option.setOnClickListener(v -> host.selectAudio(quality));
            group.addView(option, new RadioGroup.LayoutParams(0, -1, 1f));
        }
        return group;
    }

    private void chooseInterval() {
        int period = Settings.interval(host);
        new AlertDialog.Builder(host).setTitle("位置采样间隔")
                .setSingleChoiceItems(new String[]{"每 30 秒","每 2 分钟","每 5 分钟"},
                        period == 30 ? 0 : period == 120 ? 1 : 2, (dialog, pos) -> {
                            Settings.interval(host, new int[]{30,120,300}[pos]);
                            dialog.dismiss();
                            host.applySelection("gps");
                        }).setNegativeButton("取消", null).show();
    }
    boolean expanded(){return expanded;}
    void refresh(){
        String today = calendar.format(new Date());
        if (!today.contentEquals(date.getText())) date.setText(today);
        refreshAlbum();
        boolean r=RecorderService.running, mic=Settings.enabled(host,"mic"), gps=Settings.enabled(host,"gps");
        long sec=r?Math.max(0,(System.currentTimeMillis()-RecorderService.startedAt)/1000):0;
        if (signal.getBackground() == null || signal.isSelected() != r) {
            signal.setSelected(r);
            signal.setBackground(bg(r ? 0xff219a80 : 0xff849598, 5));
            headline.setText(r ? "正在记录" : "已暂停");
        }
        subtitle.setText(String.format(Locale.ROOT,"%02d:%02d:%02d",sec/3600,(sec/60)%60,sec%60));
        toggle.setText(r?"暂停记录":"开始记录");mark.setVisibility(r?VISIBLE:GONE);
        for(int i=0;i<5;i++)if (flips[i]!=null) flips[i].set(Settings.enabled(host,keys[i]));
        int t=Settings.interval(host);
        String interval = t == 30 ? host.getString(R.string.duration_seconds, t)
                : host.getString(R.string.duration_minutes, t / 60);
        hints[0].setText(host.getString(R.string.settings_hint, interval));
        AudioQuality quality = Settings.audioQuality(host);
        qualityRow.check(qualityRow.findViewWithTag(quality).getId());
        hints[1].setText(quality == AudioQuality.OFF ? "已关闭" : quality == AudioQuality.HIGH ? "约 44 MB/h" : "约 8 MB/h");
        hints[2].setText("步数与网络");
        boolean usage=UsageTimeline.active(host);
        flips[6].set(usage);
        hints[6].setText(usage?"切换时间":"未记录");
        hints[3].setText(Settings.enabled(host,"payments")&&!PaymentNotificationService.accessGranted(host)?"未授权":"消费与订单");
        hints[4].setText(Settings.enabled(host,"upload")?"每小时":"暂存本机");
        String note=!gps&&!mic?"开启位置或录音后就能开始记录。":
          r&&mic&&!RecorderService.microphoneOk?"麦克风不可用，请检查权限。":
          r&&gps&&!host.hasLocation()?"位置权限未开启。":
          "";
        footer.setText(note);
        footer.setVisibility(note.isEmpty() ? GONE : VISIBLE);
    }
    private View icon(int n){
        return new View(host){
            final Paint p=new Paint(Paint.ANTI_ALIAS_FLAG);
            final Path q=new Path();
            final int[] h={3,6,10,5,8,3};
            @Override protected void onDraw(Canvas c){
                c.scale(getWidth()/32f,getHeight()/32f);p.setColor(host.getColor(R.color.good));
                p.setStrokeWidth(2.35f);p.setStyle(Paint.Style.STROKE);p.setStrokeCap(Paint.Cap.ROUND);p.setStrokeJoin(Paint.Join.ROUND);
                q.reset();
                if(n==0){q.moveTo(6,15);q.lineTo(25,7);q.lineTo(17,26);q.lineTo(15,17);q.close();p.setStyle(Paint.Style.FILL);c.drawPath(q,p);}
                if(n==1){for(int i=0;i<h.length;i++)c.drawLine(6+i*4,16-h[i],6+i*4,16+h[i],p);}
                if(n==2){q.moveTo(5,17);q.lineTo(10,17);q.lineTo(14,7);q.lineTo(18,25);q.lineTo(21,14);q.lineTo(23,17);q.lineTo(27,17);c.drawPath(q,p);}
                if(n==3){c.drawRoundRect(6,9,26,23,3,3,p);c.drawLine(7,13,25,13,p);c.drawLine(10,19,14,19,p);}
                if(n==6){
                    p.setStyle(Paint.Style.FILL);
                    c.drawRoundRect(7,15,11,24,1.8f,1.8f,p);
                    c.drawRoundRect(14,7,18,24,1.8f,1.8f,p);
                    c.drawRoundRect(21,11,25,24,1.8f,1.8f,p);
                }
                if(n==5){
                    c.drawRoundRect(5.5f,7,26.5f,25,3,3,p);p.setStyle(Paint.Style.FILL);c.drawCircle(12,12.5f,2,p);
                    q.moveTo(7,22);q.lineTo(13,16);q.lineTo(16,19);q.lineTo(20,14);q.lineTo(25,20);q.lineTo(25,23);q.lineTo(7,23);q.close();c.drawPath(q,p);
                }
                if(n==4){c.drawLine(16,20,16,6,p);c.drawLine(10,12,16,6,p);c.drawLine(16,6,22,12,p);
                    q.moveTo(7,18);q.lineTo(7,24);q.lineTo(25,24);q.lineTo(25,18);c.drawPath(q,p);}
            }
        };
    }
    private class Flip extends View {
        boolean on;float val;
        final android.animation.ArgbEvaluator colors = new android.animation.ArgbEvaluator();
        final int onColor = host.getColor(R.color.switch_on), offColor = host.getColor(R.color.switch_off);
        final Paint paint=new Paint(Paint.ANTI_ALIAS_FLAG);
        android.animation.ValueAnimator animation;
        Flip(Context c){super(c);setFocusable(true);}
        void set(boolean v){
            if(on==v)return;on=v;
            if(animation!=null)animation.cancel();
            if(!isLaidOut()){val=v?1:0;invalidate();return;}
            animation=android.animation.ValueAnimator.ofFloat(val,v?1:0);
            animation.setDuration(170);
            animation.addUpdateListener(x->{val=(float)x.getAnimatedValue();invalidate();});animation.start();
        }
        @Override public void onInitializeAccessibilityNodeInfo(android.view.accessibility.AccessibilityNodeInfo info){
            super.onInitializeAccessibilityNodeInfo(info);info.setClassName("android.widget.Switch");info.setCheckable(true);info.setChecked(on);
        }
        @Override protected void onDraw(Canvas c){
            float cx=getWidth()/2f,cy=getHeight()/2f;
            paint.setColor((int)colors.evaluate(val,offColor,onColor));
            c.drawRoundRect(cx-d(21),cy-d(12),cx+d(21),cy+d(12),d(12),d(12),paint);
            float x=cx+(val-.5f)*d(18);
            paint.setColor(0x22000000);c.drawCircle(x,cy+d(1),d(10),paint);
            paint.setColor(Color.WHITE);c.drawCircle(x,cy,d(10),paint);
        }
    }
    private int d(int n){return Math.round(n*getResources().getDisplayMetrics().density);}
    private LinearLayout line(){LinearLayout l=new LinearLayout(host);l.setGravity(Gravity.CENTER_VERTICAL);return l;}
    private GradientDrawable bg(int fill,int r){GradientDrawable g=new GradientDrawable();g.setColor(fill);g.setCornerRadius(d(r));return g;}
    private TextView txt(String s,int size,int fg,boolean bold){
        TextView t=new TextView(host);t.setText(s);t.setTextSize(size);t.setTextColor(fg);
        if(bold)t.setTypeface(Typeface.create("sans-serif-medium",Typeface.NORMAL));return t;
    }
    private TextView button(String s,int fill,int fg){
        TextView t=txt(s,15,fg,true);t.setGravity(Gravity.CENTER);
        t.setMaxLines(1);
        t.setAutoSizeTextTypeUniformWithConfiguration(10,15,1,android.util.TypedValue.COMPLEX_UNIT_SP);
        t.setPadding(d(6),0,d(6),0);
        t.setBackground(new RippleDrawable(ColorStateList.valueOf(0x1f888888),bg(fill,24),bg(Color.BLACK,24)));return t;
    }
}
