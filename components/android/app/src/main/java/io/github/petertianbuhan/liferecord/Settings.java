package io.github.petertianbuhan.liferecord;

import android.content.Context;
import android.content.SharedPreferences;

/** Server address and upload token, entered once in the app. */
final class Settings {
    private static final String FILE = "settings";
    private static final String SERVER_URL = "server_url";
    private static final String UPLOAD_TOKEN = "upload_token";
    private static final String WANT_RUNNING = "want_running";
    private static final String STARTUP_CONFIRMED = "startup_confirmed";
    private static final String AUDIO_QUALITY = "audio_quality";

    private Settings() {
    }

    static String serverUrl(Context context) {
        String value = prefs(context).getString(SERVER_URL, "");
        return value.endsWith("/") ? value.substring(0, value.length() - 1) : value;
    }

    static String uploadToken(Context context) {
        return prefs(context).getString(UPLOAD_TOKEN, "");
    }

    static boolean serverConfigured(Context context) {
        return serverUrl(context).startsWith("https://") && !uploadToken(context).isEmpty();
    }

    static void saveServer(Context context, String url, String token) {
        prefs(context).edit().putString(SERVER_URL, url.trim()).putString(UPLOAD_TOKEN, token.trim()).apply();
    }

    /** Whether the person last pressed start (true) or stop (false). Used to tell a kill from a stop. */
    static boolean wantRunning(Context context) {
        return prefs(context).getBoolean(WANT_RUNNING, false);
    }

    static void setWantRunning(Context context, boolean value) {
        prefs(context).edit().putBoolean(WANT_RUNNING, value).apply();
    }

    /** The person said they set 应用启动管理 to manual. Android gives apps no way to check this. */
    static boolean startupConfirmed(Context context) {
        return prefs(context).getBoolean(STARTUP_CONFIRMED, false);
    }

    static void setStartupConfirmed(Context context, boolean value) {
        prefs(context).edit().putBoolean(STARTUP_CONFIRMED, value).apply();
    }

    static boolean enabled(Context c,String name) {
        if (name.equals("mic")) return audioQuality(c) != AudioQuality.OFF;
        return prefs(c).getBoolean(name,true);
    }
    static void enable(Context c,String name,boolean value){
        prefs(c).edit().putBoolean(name,value).apply();
    }
    static int interval(Context c) {return prefs(c).getInt("period",30);}
    static void interval(Context c,int seconds) {prefs(c).edit().putInt("period",seconds).apply();}

    static AudioQuality audioQuality(Context context) {
        SharedPreferences p = prefs(context);
        return AudioQuality.resolve(p.getString(AUDIO_QUALITY, null), p.getBoolean("mic", true),
                p.getString("audio_mode", null));
    }

    static void setAudioQuality(Context context, AudioQuality quality) {
        prefs(context).edit().putString(AUDIO_QUALITY, quality.id).remove("mic").remove("audio_mode").apply();
    }

    private static SharedPreferences prefs(Context context) {
        return context.getApplicationContext().getSharedPreferences(FILE, Context.MODE_PRIVATE);
    }
}
