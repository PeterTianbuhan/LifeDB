package io.github.petertianbuhan.liferecord;

import android.app.AppOpsManager;
import android.app.usage.UsageEvents;
import android.app.usage.UsageStatsManager;
import android.content.Context;
import android.content.SharedPreferences;
import android.os.Process;
import android.os.UserManager;

/** Pull transitions on the existing I/O thread; never collect activity names or intent data. */
final class UsageTimeline {
    static final String KEY="usage";
    private static final long WEEK=7*24*EventLog.HOUR_MS;
    private static SharedPreferences prefs(Context c){return c.getSharedPreferences("app_time",0);}

    static boolean granted(Context c) {
        try {
            int mode=c.getSystemService(AppOpsManager.class).checkOpNoThrow(
                    AppOpsManager.OPSTR_GET_USAGE_STATS,Process.myUid(),c.getPackageName());
            return mode==AppOpsManager.MODE_ALLOWED;
        } catch(SecurityException e){return false;}
    }
    static boolean active(Context c){return prefs(c).getBoolean(KEY,false)&&granted(c);}
    static void change(Context c,boolean enabled) {
        SharedPreferences p=prefs(c);
        SharedPreferences.Editor e=p.edit().putBoolean(KEY,enabled);
        if(!enabled || p.contains("until")) e.putLong("until",System.currentTimeMillis());
        e.apply();
    }
    static void pause(Context c) {
        SharedPreferences p=prefs(c);
        if(p.getBoolean(KEY,false))p.edit().putBoolean("paused",true).apply();
    }
    static void resume(Context c) {
        SharedPreferences p=prefs(c);
        if(p.getBoolean("paused",false))p.edit().remove("paused").putLong("until",System.currentTimeMillis()).apply();
    }
    static void collect(Context c,EventLog events) {
        SharedPreferences p=prefs(c);
        if(!p.getBoolean(KEY,false)||p.getBoolean("paused",false))return;
        if(!c.getSystemService(UserManager.class).isUserUnlocked())return;
        if(!granted(c)){change(c,false);return;}
        long end=System.currentTimeMillis();
        long begin=Math.max(end-WEEK,p.getLong("until",0L));
        if(begin>=end)return;
        try {
            UsageStatsManager usage=c.getSystemService(UsageStatsManager.class);
            UsageEvents.Event item=new UsageEvents.Event();
            for(long t=begin;t<end;){
                long next=Math.min(t+6*EventLog.HOUR_MS,end);
                UsageEvents list=usage.queryEvents(t,next);
                if(list==null)return;
                while(list.hasNextEvent() && list.getNextEvent(item)){
                    if(!p.getBoolean(KEY,false)||p.getBoolean("paused",false))return;
                    long at=item.getTimeStamp();
                    if(at<t||at>=next)continue;
                    String state;
                    String app=item.getPackageName();
                    switch(item.getEventType()){
                        case UsageEvents.Event.ACTIVITY_RESUMED: state="resume";break;
                        case UsageEvents.Event.ACTIVITY_PAUSED: state="pause";break;
                        case UsageEvents.Event.DEVICE_SHUTDOWN:
                        case UsageEvents.Event.DEVICE_STARTUP:
                        case UsageEvents.Event.KEYGUARD_SHOWN:
                        case UsageEvents.Event.SCREEN_NON_INTERACTIVE:
                            state="reset";app="";break;
                        default:continue;
                    }
                    if(app!=null&&!events.tryLog("app_state",at,"app",app,"state",state))return;
                }
                if(!p.getBoolean(KEY,false)||p.getBoolean("paused",false)||!granted(c))return;
                p.edit().putLong("until",next).apply();
                t=next;
            }
        }catch(RuntimeException ignored){ /* no cursor advance for unavailable input */ }
    }
    private UsageTimeline(){}
}
