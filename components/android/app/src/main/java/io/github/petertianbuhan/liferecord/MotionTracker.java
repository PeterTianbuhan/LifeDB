package io.github.petertianbuhan.liferecord;

import android.content.Context;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.hardware.TriggerEvent;
import android.hardware.TriggerEventListener;
import android.os.Handler;
import android.os.SystemClock;

/**
 * One "how much did the phone shake" number per minute, from the plain accelerometer.
 *
 * The sensor hub batches readings for up to a minute before waking the app. The linear-acceleration
 * sensor is not used because on many phones it is fused with the gyroscope and costs more.
 * Also decides whether the person is moving, which turns GPS on and off.
 */
final class MotionTracker implements SensorEventListener {
    interface Listener {
        void onMinute(long minuteStartMs, double shakeStdDev, int samples);

        void onMovingChanged(boolean moving, long atMs);
    }

    private static final int SAMPLING_PERIOD_US = 100_000; // 10 Hz
    private static final int MAX_REPORT_LATENCY_US = 60_000_000;
    static final double MOVING_STD_DEV = 1.0d; // walking is usually above 2 m/s²
    private static final int STILL_AFTER_QUIET_MINUTES = 5;

    private final SensorManager sensorManager;
    private final Sensor accelerometer;
    private final Sensor significantMotion;
    private final Handler handler;
    private final Listener listener;
    private final TriggerEventListener triggerListener = new TriggerEventListener() {
        @Override
        public void onTrigger(TriggerEvent event) {
            handler.post(() -> {
                if (running) {
                    setMoving(true, System.currentTimeMillis());
                }
            });
        }
    };

    private boolean running;
    private boolean moving = true; // assume moving at start so the first position gets fixed
    private int quietMinutes;
    private long minute = -1L;
    private int count;
    private double sum;
    private double sumSquares;

    MotionTracker(Context context, Handler handler, Listener listener) {
        this.handler = handler;
        this.listener = listener;
        sensorManager = (SensorManager) context.getSystemService(Context.SENSOR_SERVICE);
        accelerometer = sensorManager == null ? null : sensorManager.getDefaultSensor(Sensor.TYPE_ACCELEROMETER);
        significantMotion = sensorManager == null ? null : sensorManager.getDefaultSensor(Sensor.TYPE_SIGNIFICANT_MOTION);
    }

    boolean start() {
        if (running || accelerometer == null) {
            return false;
        }
        running = sensorManager.registerListener(this, accelerometer, SAMPLING_PERIOD_US, MAX_REPORT_LATENCY_US, handler);
        return running;
    }

    void stop() {
        if (!running) {
            return;
        }
        running = false;
        sensorManager.unregisterListener(this);
        if (significantMotion != null) {
            sensorManager.cancelTriggerSensor(triggerListener, significantMotion);
        }
        flushMinute();
    }

    boolean isMoving() {
        return moving;
    }

    @Override
    public void onSensorChanged(SensorEvent event) {
        // Batched events arrive late; convert their sensor timestamp to wall-clock time.
        long eventWallMs = System.currentTimeMillis() - (SystemClock.elapsedRealtimeNanos() - event.timestamp) / 1_000_000L;
        long eventMinute = eventWallMs / 60_000L;
        if (eventMinute != minute) {
            flushMinute();
            minute = eventMinute;
        }
        double x = event.values[0];
        double y = event.values[1];
        double z = event.values[2];
        double magnitude = Math.sqrt(x * x + y * y + z * z);
        sum += magnitude;
        sumSquares += magnitude * magnitude;
        count++;
    }

    @Override
    public void onAccuracyChanged(Sensor sensor, int accuracy) {
    }

    private void flushMinute() {
        if (minute < 0 || count == 0) {
            return;
        }
        double mean = sum / count;
        double stdDev = Math.sqrt(Math.max(0.0d, sumSquares / count - mean * mean));
        long minuteStartMs = minute * 60_000L;
        listener.onMinute(minuteStartMs, stdDev, count);
        if (stdDev >= MOVING_STD_DEV) {
            quietMinutes = 0;
            setMoving(true, minuteStartMs);
        } else if (++quietMinutes >= STILL_AFTER_QUIET_MINUTES) {
            setMoving(false, minuteStartMs + 60_000L);
        }
        count = 0;
        sum = 0.0d;
        sumSquares = 0.0d;
    }

    private void setMoving(boolean value, long atMs) {
        if (value) {
            quietMinutes = 0;
        }
        if (moving == value) {
            return;
        }
        moving = value;
        if (!value && significantMotion != null) {
            // Wakes us as soon as the person starts walking again, without polling.
            sensorManager.requestTriggerSensor(triggerListener, significantMotion);
        }
        listener.onMovingChanged(value, atMs);
    }
}
