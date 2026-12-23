package io.github.petertianbuhan.liferecord;

import android.Manifest;
import android.annotation.SuppressLint;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.os.BatteryManager;
import android.os.Build;
import android.os.Handler;

/**
 * Things the phone already knows and tells for free: screen on/off/unlock, battery, step counter.
 */
final class PhoneStateTracker {
    interface Listener {
        void onScreen(String state, long atMs);

        void onBattery(int percent, boolean charging, int plugged, float temperatureC, long atMs);

        void onSteps(long totalSinceBoot, long atMs);
    }

    private static final int STEP_LATENCY_US = 5 * 60_000_000;
    private static final long STEP_MIN_INTERVAL_MS = 5 * 60_000L;

    private final Context context;
    private final Handler handler;
    private final Listener listener;
    private final SensorManager sensorManager;
    private final Sensor stepCounter;

    private boolean running;
    private int lastPercent = -1;
    private boolean lastCharging;
    private int lastPlugged=-1;
    private long lastStepsAt;
    private float pendingSteps = -1f;
    private long pendingStepsAt;

    private final BroadcastReceiver screenReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            String action = intent.getAction();
            long now = System.currentTimeMillis();
            if (Intent.ACTION_SCREEN_ON.equals(action)) {
                listener.onScreen("on", now);
            } else if (Intent.ACTION_SCREEN_OFF.equals(action)) {
                listener.onScreen("off", now);
                flushSteps();
            } else if (Intent.ACTION_USER_PRESENT.equals(action)) {
                listener.onScreen("unlock", now);
            }
        }
    };

    private final BroadcastReceiver batteryReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            handleBattery(intent);
        }
    };

    private final SensorEventListener stepListener = new SensorEventListener() {
        @Override
        public void onSensorChanged(SensorEvent event) {
            pendingSteps = event.values[0];
            pendingStepsAt = System.currentTimeMillis();
            if (pendingStepsAt - lastStepsAt >= STEP_MIN_INTERVAL_MS) {
                flushSteps();
            }
        }

        @Override
        public void onAccuracyChanged(Sensor sensor, int accuracy) {
        }
    };

    PhoneStateTracker(Context context, Handler handler, Listener listener) {
        this.context = context.getApplicationContext();
        this.handler = handler;
        this.listener = listener;
        sensorManager = (SensorManager) context.getSystemService(Context.SENSOR_SERVICE);
        stepCounter = sensorManager == null ? null : sensorManager.getDefaultSensor(Sensor.TYPE_STEP_COUNTER);
    }

    void start() {
        if (running) {
            return;
        }
        running = true;
        IntentFilter screen = new IntentFilter();
        screen.addAction(Intent.ACTION_SCREEN_ON);
        screen.addAction(Intent.ACTION_SCREEN_OFF);
        screen.addAction(Intent.ACTION_USER_PRESENT);
        register(screenReceiver, screen);
        Intent sticky = register(batteryReceiver, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
        if (sticky != null) {
            handleBattery(sticky);
        }
        if (stepCounter != null && context.checkSelfPermission(Manifest.permission.ACTIVITY_RECOGNITION) == PackageManager.PERMISSION_GRANTED) {
            sensorManager.registerListener(stepListener, stepCounter, SensorManager.SENSOR_DELAY_NORMAL, STEP_LATENCY_US, handler);
        }
    }

    void stop() {
        if (!running) {
            return;
        }
        running = false;
        context.unregisterReceiver(screenReceiver);
        context.unregisterReceiver(batteryReceiver);
        if (stepCounter != null) {
            sensorManager.unregisterListener(stepListener);
        }
        flushSteps();
    }

    int batteryPercent() {
        return lastPercent;
    }

    boolean charging() {
        return lastCharging;
    }

    @SuppressLint("UnspecifiedRegisterReceiverFlag") // the flag only exists from Android 13
    private Intent register(BroadcastReceiver receiver, IntentFilter filter) {
        // Only system broadcasts are wanted; they still arrive when the receiver is not exported.
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            return context.registerReceiver(receiver, filter, null, handler, Context.RECEIVER_NOT_EXPORTED);
        }
        return context.registerReceiver(receiver, filter, null, handler);
    }

    private void flushSteps() {
        if (pendingSteps < 0f) {
            return;
        }
        listener.onSteps((long) pendingSteps, pendingStepsAt);
        lastStepsAt = pendingStepsAt;
        pendingSteps = -1f;
    }

    private void handleBattery(Intent intent) {
        int level = intent.getIntExtra(BatteryManager.EXTRA_LEVEL, -1);
        int scale = intent.getIntExtra(BatteryManager.EXTRA_SCALE, 100);
        if (level < 0 || scale <= 0) {
            return;
        }
        int percent = Math.round(level * 100f / scale);
        int status = intent.getIntExtra(BatteryManager.EXTRA_STATUS, -1);
        boolean charging = status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL;
        int plugged = intent.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0);
        float temperature = intent.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, 0) / 10f;
        if (percent == lastPercent && charging == lastCharging && plugged == lastPlugged) {
            return; // the broadcast also fires for voltage and temperature changes
        }
        lastPercent = percent;
        lastCharging = charging;
        lastPlugged = plugged;
        listener.onBattery(percent, charging, plugged, temperature, System.currentTimeMillis());
    }
}
