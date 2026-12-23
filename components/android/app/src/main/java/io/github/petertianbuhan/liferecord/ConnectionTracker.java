package io.github.petertianbuhan.liferecord;

import android.content.Context;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.os.Handler;
import java.util.Objects;

/** Only default transport flags; no network names, addresses, traffic or identifiers. */
final class ConnectionTracker extends ConnectivityManager.NetworkCallback {
    private final ConnectivityManager cm;
    private final EventLog events;
    private volatile boolean running;
    private Network current;
    private String last;
    ConnectionTracker(Context c,EventLog e){
        cm=c.getSystemService(ConnectivityManager.class);
        events=e;
    }
    void start(Handler io){
        if(cm==null)return;
        running=true;
        try {
            cm.registerDefaultNetworkCallback(this,io);
            io.post(()->{if(running&&cm.getActiveNetwork()==null)record(null);});
        } catch(RuntimeException e){running=false;}
    }
    void stop(){
        if(!running)return;
        running=false;
        try{cm.unregisterNetworkCallback(this);}catch(IllegalArgumentException ignored){}
    }
    @Override public void onAvailable(Network n){current=n;}
    @Override public void onLost(Network n){
        if(Objects.equals(current,n)){
            current=null;
            if(cm.getActiveNetwork()==null)record(null);
        }
    }
    @Override public void onCapabilitiesChanged(Network n,NetworkCapabilities caps){
        if(Objects.equals(current,n))record(caps);
    }
    private void record(NetworkCapabilities nc){
        if(!running)return;
        String kind=nc==null?"offline":
            nc.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)?"wifi":
            nc.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)?"cellular":
            nc.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET)?"ethernet":"other";
        boolean vpn=nc!=null && nc.hasTransport(NetworkCapabilities.TRANSPORT_VPN);
        boolean metered=nc!=null && !nc.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED);
        boolean valid=nc!=null && nc.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED);
        String signature=kind+vpn+metered+valid;
        if(signature.equals(last))return;
        last=signature;
        events.log("network",System.currentTimeMillis(),"transport",kind,"vpn",vpn,"metered",metered,"validated",valid);
    }
}
