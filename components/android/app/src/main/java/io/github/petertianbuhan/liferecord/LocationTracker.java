package io.github.petertianbuhan.liferecord;

import android.Manifest;
import android.annotation.SuppressLint;
import android.content.Context;
import android.content.pm.PackageManager;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.os.Handler;

/**
 * Active location only while moving. While still, only a passive listener runs: it receives fixes
 * that other apps asked for, at no extra cost.
 */
final class LocationTracker {
    interface Listener {
        void onLocation(Location location, String reason);
    }

    private static final long MOVING_INTERVAL_MS = 30_000L;
    private static final float MOVING_DISTANCE_M = 15.0f;
    private static final long PASSIVE_INTERVAL_MS = 60_000L;

    private final Context context;
    private final LocationManager locationManager;
    private final Handler handler;
    private final Listener listener;
    private final LocationListener activeListener = location -> deliver(location, "moving");
    private final LocationListener passiveListener = location -> deliver(location, "passive");

    private volatile boolean running;
    private final int seconds;
    private android.os.CancellationSignal fix;
    private final Runnable cancelFix=()->{if(fix!=null)fix.cancel();};
    private final Runnable nextFix=new Runnable(){
        @Override public void run(){
            if (!running || !active) return;
            fixOnce("moving");
            handler.postDelayed(this,seconds*1000L);
        }
    };
    private boolean active;
    private long lastDeliveredAt;

    LocationTracker(Context context, Handler handler, Listener listener) {
        seconds = Settings.interval(context);
        this.context = context.getApplicationContext();
        this.handler = handler;
        this.listener = listener;
        locationManager = (LocationManager) context.getSystemService(Context.LOCATION_SERVICE);
    }

    @SuppressLint("MissingPermission")
    boolean start(boolean moving) {
        if (running || locationManager == null || !hasPermission()) {
            return false;
        }
        running = true;
        if (locationManager.getAllProviders().contains(LocationManager.PASSIVE_PROVIDER)) {
            locationManager.requestLocationUpdates(LocationManager.PASSIVE_PROVIDER, PASSIVE_INTERVAL_MS, 0f,
                    passiveListener, handler.getLooper());
        }
        if(seconds == 30 || !moving)fixOnce("start");
        setMoving(moving);
        return true;
    }

    void stop() {
        if (!running) {
            return;
        }
        running = false;
        handler.removeCallbacks(nextFix);
        handler.removeCallbacks(cancelFix);
        cancelFix.run();
        locationManager.removeUpdates(activeListener);
        locationManager.removeUpdates(passiveListener);
        active = false;
    }

    @SuppressLint("MissingPermission")
    void setMoving(boolean moving) {
        if (!running || moving == active) {
            return;
        }
        String provider = activeProvider();
        if (moving && provider != null) {
            active = true;
            if(seconds==30){
                locationManager.requestLocationUpdates(provider, MOVING_INTERVAL_MS, MOVING_DISTANCE_M,
                        activeListener, handler.getLooper());
            } else {
                handler.post(nextFix);
            }
        } else if (!moving) {
            locationManager.removeUpdates(activeListener);
            active = false;
            handler.removeCallbacks(nextFix);
            fixOnce("settled");
        }
    }

    boolean isActive() {
        return active;
    }

    @SuppressLint("MissingPermission")
    private void fixOnce(String reason) {
        String provider = activeProvider();
        if (provider == null) {
            return;
        }
        handler.removeCallbacks(cancelFix);
        cancelFix.run();
        fix=new android.os.CancellationSignal();
        if(seconds>30)handler.postDelayed(cancelFix,20000L);
        locationManager.getCurrentLocation(provider, fix, handler::post, location -> {
            if (location != null && running) {
                listener.onLocation(location, reason);
            }
        });
    }

    private void deliver(Location location, String reason) {
        if (!running) {
            return;
        }
        // Passive fixes can come in bursts from other apps; one per 20 s is plenty.
        if ("passive".equals(reason) && location.getTime() - lastDeliveredAt < 20_000L) {
            return;
        }
        lastDeliveredAt = location.getTime();
        listener.onLocation(location, reason);
    }

    private String activeProvider() {
        boolean precise = context.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
        if (precise && locationManager.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
            return LocationManager.GPS_PROVIDER;
        }
        if (locationManager.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) {
            return LocationManager.NETWORK_PROVIDER;
        }
        return null;
    }

    private boolean hasPermission() {
        return context.checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED
                || context.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }
}
