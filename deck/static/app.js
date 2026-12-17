(function(){
 function _readMetaToken(){
  var m=document.querySelector('meta[name="deck-token"]');
  return (m&&m.getAttribute("content"))||"";
 }
 function _readQueryToken(){
  var s=location.search||"";
  var m=s.match(/[?&]deck_token=([^&]+)/);
  if(!m)return "";
  var tok=decodeURIComponent(m[1]);
  try{sessionStorage.setItem("deck_token",tok);}catch(e){}
  try{
   if(window.history&&history.replaceState){
    var clean=s.replace(/([?&])deck_token=[^&]*&?/,"$1").replace(/[?&]$/,"");
    history.replaceState(null,"",location.pathname+clean+(location.hash||""));
   }
  }catch(e){}
  return tok;
 }
 window.deckToken=function(){
  var t=_readMetaToken()||_readQueryToken();
  if(t){try{sessionStorage.setItem("deck_token",t);}catch(e){}return t;}
  try{return sessionStorage.getItem("deck_token")||"";}catch(e){return "";}
 };
 var _authPromptOpen=false;
 window.showDeckAuthPrompt=function(){
  if(_authPromptOpen||document.getElementById("deckAuthOverlay"))return;
  _authPromptOpen=true;
  var ov=document.createElement("div");
  ov.id="deckAuthOverlay";
  ov.style.cssText="position:fixed;inset:0;z-index:99999;background:rgba(0,0,0,0.92);display:flex;align-items:center;justify-content:center;font-family:'JetBrains Mono',monospace;color:#e8ecf4";
  ov.innerHTML='<div style="width:420px;max-width:92vw;background:#080c17;border:1px solid #22293b;padding:24px">'+
   '<div style="color:#2dccd3;font-size:12px;font-weight:700;letter-spacing:1.4px;margin-bottom:8px">GHOST DECK // AUTH REQUIRED</div>'+
   '<div style="color:#98a2b6;font-size:12px;margin-bottom:14px">Enter bearer token from /root/deck/deck_token</div>'+
   '<input id="deckAuthInput" type="password" autocomplete="off" placeholder="Bearer token" style="width:100%;padding:10px;background:#05080f;border:1px solid #323b52;color:#ffffff;font-family:inherit;font-size:13px;margin-bottom:12px">'+
   '<button id="deckAuthBtn" style="width:100%;padding:10px;background:#2dccd3;color:#000000;border:0;font-family:inherit;font-weight:700;letter-spacing:1px;cursor:pointer">AUTHENTICATE</button>'+
   '</div>';
  document.body.appendChild(ov);
  var inp=document.getElementById("deckAuthInput");
  var btn=document.getElementById("deckAuthBtn");
  function submit(){
   var v=(inp.value||"").trim();
   if(!v)return;
   try{sessionStorage.setItem("deck_token",v);}catch(e){}
   location.reload();
  }
  btn.onclick=submit;
  inp.onkeydown=function(ev){if(ev.key==="Enter")submit();};
  setTimeout(function(){try{inp.focus();}catch(e){}},50);
 };
 var _origFetch=window.fetch;
 if(_origFetch){
  window.fetch=function(input,init){
   var url=typeof input==="string"?input:(input&&input.url?input.url:"");
   var isProtected=url&&(url.indexOf("/api/")===0||url.indexOf("/ring/")===0||url.indexOf("/ham/")===0||url.indexOf("/map")===0);
   if(isProtected){
    var tok=window.deckToken();
    init=init?Object.assign({},init):{};
    var hdrs={};
    if(init.headers){
     if(typeof Headers!=="undefined"&&init.headers instanceof Headers){
      init.headers.forEach(function(v,k){hdrs[k]=v;});
     }else{
      for(var k in init.headers){if(init.headers.hasOwnProperty(k))hdrs[k]=init.headers[k];}
     }
    }
    if(tok&&!hdrs["Authorization"]&&!hdrs["authorization"]){
     hdrs["Authorization"]="Bearer "+tok;
    }
    init.headers=hdrs;
   }
   return _origFetch.call(window,input,init).then(function(resp){
    if(isProtected&&resp&&resp.status===401){window.showDeckAuthPrompt();}
    return resp;
   });
  };
 }
})();

var M=null,ws=null,lastMsg=0,t0=null,hist=[],seen={},HIST=null,VIEW="hud",IS_CACHED=false,CACHE_TS=0,_lastSave=0;
function saveCache(){if(!M||IS_CACHED)return;var now=Date.now();if(now-_lastSave<4000)return;_lastSave=now;
 try{localStorage.setItem("deck_swr_v1",JSON.stringify({ts:now,M:M,OCC:OCC||{},PRES:PRES||0,WATCH:WATCH||{},INS:INS||null}));}catch(e){}}
function loadCache(){try{var raw=localStorage.getItem("deck_swr_v1");if(!raw)return false;
 var c=JSON.parse(raw);if(!c||!c.M)return false;
 M=c.M;OCC=c.OCC||{};PRES=c.PRES||0;WATCH=c.WATCH||{};INS=c.INS||null;
 IS_CACHED=true;CACHE_TS=c.ts||Date.now();lastMsg=CACHE_TS;return true;}catch(e){return false;}}
var NOW=Date.now();
function $(id){return document.getElementById(id);}
function esc(s){return String(s==null?"-":s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");}
function midMac(s){s=String(s||"");if(s.length===17&&s.charAt(2)===":"&&s.charAt(14)===":")return s.slice(0,6)+"…"+s.slice(12);return s;}
function ago(ts){if(!ts)return "-";var d=NOW/1000-ts;if(d<0)d=0;
 if(d<90)return Math.round(d)+"s";if(d<5400)return Math.round(d/60)+"m";
 if(d<172800)return (d/3600).toFixed(1)+"h";return Math.round(d/86400)+"d";}
function fit(){var w=innerWidth,h=innerHeight,s=Math.min(w/1920,h/1200);
 var st=$("stage");st.style.transform="scale("+s+")";st.style.transformOrigin="0 0";
 st.style.left=Math.max(0,(w-1920*s)/2)+"px";st.style.top=Math.max(0,(h-1200*s)/2)+"px";}
addEventListener("resize",fit);fit();
function bandOf(e){if(e==null)return "?";var r=[[0,599,"B1"],[600,1199,"B2"],[1200,1399,"B3"],[1400,1649,"B5"],[1650,1714,"B8"],[1750,1784,"B20"],[1850,1919,"B28"],[1950,1999,"B25"],[2000,2149,"B7"],[2150,2179,"B13"],[2180,2249,"B14"],[2250,2299,"B12"],[2300,2399,"B17"],[2600,2649,"B38"],[2650,2729,"B41"],[2730,2849,"B42"],[2850,2919,"B43"],[2920,3019,"B48"]];
 for(var i=0;i<r.length;i++)if(e>=r[i][0]&&e<=r[i][1])return r[i][2];return "?";}
function bandFreq(band,e){var t={B1:[0,2110,55],B2:[600,1930,45],B3:[1200,1805,35],B4:[1300,1710,20],B5:[1400,869,25],B7:[2000,2620,65],B8:[2500,925,35],B12:[2300,729,30],B13:[2150,777,28],B14:[2180,788,28],B17:[2560,704,30],B20:[2400,791,30],B25:[2250,1900,45],B28:[2700,758,30],B66:[1250,2110,35],B71:[3150,703,40]};
 var v=t[band];if(!v||e==null)return null;
 var fd=v[1]+0.1*(e-v[0]);return {dl:fd.toFixed(1),ul:(fd-v[2]).toFixed(1)};}
function normContacts(){var out=[],i,s=M.state||{};
 var cells=s.lte_cells||[];
 for(i=0;i<cells.length;i++){var c=cells[i];
  var key="L:"+(c.pci!=null?c.pci:"?")+":"+(c.earfcn!=null?c.earfcn:"?");
  var bd0=bandOf(c.earfcn),fr0=bandFreq(bd0,c.earfcn);
  var lmhz=fr0?parseFloat(fr0.dl):1950;
  out.push({key:key,type:"LTE CELL",skey:"c:"+(c.pci!=null?c.pci:"?"),id:"PCI "+(c.pci!=null?c.pci:"?"),
   id2:(c.mib?("MIB "+c.mib.dl_bw+" "+(c.mib.phich||"")):""),
   freq:(c.earfcn!=null?(bd0+(fr0?" "+fr0.dl+"/"+fr0.ul+" MHz":" / "+c.earfcn)):"-"),
   mhz:lmhz,sig:(c.rsrp!=null?c.rsrp:null),first:(c.t!=null?c.t:NOW/1000),last:(c.t!=null?c.t:NOW/1000),
   src:c.src||"diag"});}
 var wifis=M.wifi||[];
 for(i=0;i<wifis.length;i++){var wf=wifis[i];
  var wk="W:"+wf.bssid;
  out.push({key:wk,type:"WIFI BSS",skey:"w:"+wf.bssid,id:(wf.ssid&&wf.ssid!=="?"?wf.ssid:"<hidden>"),
   id2:wf.bssid,
   freq:((wf.mhz>=3000?(wf.mhz/1000).toFixed(2)+" GHz":wf.mhz+" MHz")+" ch"+(wf.chan||"?")),
   mhz:wf.mhz||2437,sig:wf.rssi,first:wf.first,last:wf.last,src:"wifi"});}
 return out;}

var TM={on:false,t:0,play:false,iv:null};
function tmMinAgo(){return Math.max(0,Math.min(1440,Math.round((Date.now()/1000-TM.t)/60)));}
function tmSet(minAgo){TM.on=minAgo>0;TM.t=Date.now()/1000-minAgo*60;
 if(TM.on&&!TM.deep){TM.deep=true;
  fetch("/api/hists?mins=1440").then(function(r){return r.json()}).then(function(h){
   if(h&&!h.err){HISTS=h;if(M)render();}}).catch(function(){});}
 $("tmrail").style.display="flex";
 $("tmv").textContent=TM.on?("REPLAY -"+minAgo+"m  @ "+new Date(TM.t*1000).toTimeString().slice(0,5)):"LIVE";
 $("tmsl").value=minAgo;
 if(M)render();if(VIEW==="field"&&typeof FIMG!=="undefined"&&FIMG)fieldLoop();}
function tmLive(){TM.on=false;TM.t=0;TM.play=false;clearInterval(TM.iv);
 $("tmrail").style.display="flex";$("tmv").textContent="LIVE";
 $("tmsl").value=0;if(M)render();}
$("tmsl").oninput=function(){tmSet(parseInt(this.value,10)||0);};
$("tmlv").onclick=tmLive;
$("tmpb").onclick=function(){if(TM.play){TM.play=false;clearInterval(TM.iv);this.textContent="PLAY";return;}
 TM.play=true;this.textContent="PAUSE";var m=tmMinAgo();
 TM.iv=setInterval(function(){m+=2;if(m>=1440){m=1440;TM.play=false;clearInterval(TM.iv);$("tmpb").textContent="PLAY";}
  tmSet(m);},250);};
function tmCons(cons){if(!TM.on||!HISTS)return cons;var t=TM.t,out=[];
 for(var i=0;i<cons.length;i++){var c=cons[i],pts=HISTS[c.skey||c.key]||[],best=null,bd=1e9;
  for(var j=0;j<pts.length;j++){var d=Math.abs(pts[j][0]-t);if(d<bd){bd=d;best=pts[j];}}
  if(best&&bd<=300){var cc={};for(var kk in c)cc[kk]=c[kk];cc.sig=best[1];cc._age=bd;out.push(cc);}}
 out.sort(function(a,b){return a._age-b._age;});return out;}
var _renderCons=null;
function render(){
 if(!M)return;NOW=Date.now();if(!t0)t0=NOW/1000;if(window.bootFeed)window.bootFeed(M);
 var s=M.state||{},w=M.watchdog||{},i;
 var d=new Date();
 $("clock").textContent=("0"+d.getHours()).slice(-2)+":"+("0"+d.getMinutes()).slice(-2)+":"+("0"+d.getSeconds()).slice(-2);
 $("date").textContent=d.toDateString().toUpperCase();
 var cons=tmCons(normContacts());
 // interleave LTE + WIFI so neither starves under the row cap
 var _lte=cons.filter(function(c){return c.type=="LTE CELL"}),
     _wif=cons.filter(function(c){return c.type!="LTE CELL"}),_mix=[],_i;
 for(_i=0;_i<Math.max(_lte.length,_wif.length);_i++){
  if(_lte[_i])_mix.push(_lte[_i]); if(_wif[_i])_mix.push(_wif[_i]);}
 cons=_mix;
 var nowS=NOW/1000;
 for(i=0;i<cons.length;i++){if(!seen[cons[i].key])seen[cons[i].key]=cons[i].first;}
 var alerts=w.alerts||[];
 var freshAl=0;for(i=0;i<alerts.length;i++){var ats=Date.parse(alerts[i].ts)/1000;if(!isNaN(ats)&&nowS-ats<3600)freshAl++;}
 var word="MONITORING",light=$("light");
 var staleSec=lastMsg?(nowS-lastMsg/1000):999;
 if(IS_CACHED){word="CACHED "+ago(CACHE_TS/1000)+" · SYNC";light.className="";}
 else if(staleSec>20){word="LINK DOWN";light.className="alert";}
 else if(freshAl>0){word="ALERT ACTIVE";light.className="alert";}
 else if(cons.length>0){word="CONTACTS LIVE";light.className="";}
 else{light.className="";}
 $("sub").textContent=word+" · TB-X704V · "+shortSt(s.lte);
 var ageS=s.ts?Date.parse(s.ts)/1000:null;
 function rbItem(k,st,sub){var live=(st||"").toUpperCase().indexOf("STANDBY")<0&&(st||"").toUpperCase().indexOf("DOWN")<0;
  return '<div class="rb-item '+(live?'st-live':'st-sb')+'"><i class="led"></i><span class="rb-k">'+k+'</span><span class="rb-v">'+esc(shortSt(st))+'</span>'+(sub?'<span class="rb-sub">'+esc(sub)+'</span>':'')+'</div>';}
 var html="";
 html+=rbItem("LTE",s.lte,((s.lte_diag_bytes||0)/1024).toFixed(0)+"K");
 html+=rbItem("WI-FI",s.wifi,(s.wifi_networks!=null?s.wifi_networks+" BSS":""));
 html+=rbItem("BLE",s.ble,"");
 html+=rbItem("GNSS",s.gnss,"");
 html+=rbItem("SDR",s.rtl_sdr,"");
 html+=rbItem("LINK",staleSec<20?"WS LIVE":"WS DOWN",M.ha_ts?("HA "+ago(M.ha_ts)):"");
 $("ribbon").innerHTML=html;
 _renderCons=cons;
 var outHtml="";
 if(!cons.length)outHtml='<div class="quiet">AIRSPACE QUIET</div>';
 for(i=0;i<cons.length&&i<30;i++){var c=cons[i];
  var isNew=nowS-seen[c.key]<86400;
  var sig;
  if(c.sig!=null&&c.sig!==0&&c.sig>-200){var q=Math.max(4,Math.min(100,(c.sig+115)*1.4));
   var sc=c.sig>-65?'':(c.sig>-82?' mid':' weak');
   sig='<span class="sigwrap"><span class="sigfill'+sc+'" style="width:'+q+'%"></span></span><span class="sigv">'+c.sig+' dBm</span>';}
  else sig='<span class="sigwrap"><span class="sigfill weak" style="width:0%"></span></span><span class="sigv dim" style="font-size:10px;letter-spacing:.6px">NO READ</span>';
  var idHtml=(c.id==="<hidden>")?'<span class="hidden-ssid">&lt;hidden&gt;</span>':esc(c.id);
  var hiCls=(HUD_HOVER&&HUD_HOVER===c.skey)?" hi":"";
  outHtml+='<div class="row'+(isNew?" new":"")+hiCls+'"'+(c.skey?' data-k="'+c.skey+'"':'')+'>'+
   '<div class="rt">'+c.type+'</div>'+
   '<div class="ri">'+(WATCH[c.skey]?'<span class="wk">★</span>':'')+idHtml+(c.id2?'<span class="dim" style="font-size:11px;font-weight:400"> '+esc(midMac(c.id2))+'</span>':'')+(isNew?'<span class="pulse">NEW</span>':'')+'</div>'+
   '<div class="rf">'+c.freq+'</div><div class="rs">'+sig+sparkSvg(c.skey)+trMark(c.skey||c.key)+'</div>'+
   '<div class="rd">'+ago(seen[c.key])+'</div><div class="ro">'+ago(c.last)+'</div>'+
   '<div class="rc">'+esc(c.src)+'</div></div>';}
 $("cb").innerHTML=outHtml;
 $("conCount").textContent=cons.length+" emitters tracked";
 var csh=$("conScrollHint");if(csh)csh.textContent=(cons.length>12?("SHOWING TOP "+Math.min(30,cons.length)+" OF "+cons.length+" · SCROLL"):(cons.length+" TOTAL"));
 occStrip();alertSound(alerts);
 var ah="";
 if(!alerts.length)ah='<div class="quiet">NO ALERTS</div>';
 for(i=alerts.length-1;i>=0&&i>alerts.length-40;i--){var a=alerts[i];
   var cls="sev-"+(a.sev||"OTHER");
   var aid=a.ts+"|"+a.rule;
   var acked=window.ACKS?window.ACKS[aid]:"";
   ah+='<div class="alr '+cls+(acked?" alr-acked":"")+'"><div class="at">'+ago(Date.parse(a.ts)/1000)+'</div>'+
    '<div class="ar">'+esc(a.rule)+(acked?'<span class="alr-state">'+acked+'</span>':'')+'</div><div class="dim">'+esc(a.data||a.key||"")+'</div>'+
    '<span class="alr-act" data-id="'+esc(aid)+'" data-st="ACK">ACK</span>'+
    '<span class="alr-act" data-id="'+esc(aid)+'" data-st="DIS">DIS</span></div>';}
 $("alrBox").innerHTML=ah;
 var acEl=$("alrCount");if(acEl)acEl.textContent=alerts.length+" EVENTS · SCROLL";
 var phyVal=(M.phy&&M.phy.last_rssi!=null)?M.phy.last_rssi:"-";
 var pv=[["PHY dBm",phyVal,"accent"],["DIAG KB",((s.lte_diag_bytes||0)/1024).toFixed(0),""],["RING",(M.ring||[]).length,""],["EMITTERS",cons.length,""],["ALERTS",alerts.length,freshAl>0?"hot":""]];
 var ph="";for(i=0;i<pv.length;i++)ph+='<div class="pstat '+pv[i][2]+'"><div class="l">'+pv[i][0]+'</div><div class="n">'+esc(pv[i][1])+'</div></div>';
 $("pTiles").innerHTML=ph;
 hist.push([Math.round(nowS),(s.lte_diag_bytes||0)/1024,cons.length]);
 if(hist.length>240)hist.shift();
 spark();timeline(cons,alerts);updateHudScope(cons);
 renderWifi();renderLte();renderAlerts();renderFx();renderFoot(s);
}
function shortSt(x){x=String(x==null?"-":x);
 if(x.indexOf("STANDBY")===0)return "STANDBY";
 if(x==="DIAG_LIVE_VIA_USB")return "LIVE";
 if(x==="CAPTURE_STANDBY_NO_SIM")return "STANDBY";
 return x.length>18?x.slice(0,17)+"…":x;}
function stTile(name,state,age,sub){
 var cls=(state||"").indexOf("STANDBY")>=0?"standby":"live";
 return '<div class="tile st-'+cls+'"><div class="tile-hd"><span class="l">'+name+'</span><span class="led '+cls+'"></span></div><div class="n '+cls+'">'+esc(shortSt(state))+'</div><div class="a">'+(age?("data "+ago(age)+" old"):"no data yet")+'</div><div class="a">'+esc(sub||"")+'</div></div>';}
function spark(){var c=$("spk"),x=c.getContext("2d"),W=544,H=132;
 x.fillStyle="#020409";x.fillRect(0,0,W,H);
 // Crisp calibrated oscilloscope graticule with 12px bottom breathing room
 var yTop=28,yMid=73,yBot=118;
 x.strokeStyle="#1a2234";x.lineWidth=1;x.beginPath();
 x.moveTo(8,yTop+0.5);x.lineTo(W-42,yTop+0.5);
 x.moveTo(8,yMid+0.5);x.lineTo(W-42,yMid+0.5);
 x.moveTo(8,yBot+0.5);x.lineTo(W-42,yBot+0.5);
 for(var gx=8;gx<=W-42;gx+=62){x.moveTo(gx+0.5,yTop);x.lineTo(gx+0.5,yBot);}x.stroke();
 var i,maxB=1;for(i=0;i<hist.length;i++)if(hist[i][1]>maxB)maxB=hist[i][1];
 if(hist.length===1){var qy0=yBot-Math.max(8,Math.min(80,hist[0][1]/maxB*72));
  x.strokeStyle="rgba(226,27,121,0.72)";x.lineWidth=1.4;x.beginPath();x.moveTo(8,qy0);x.lineTo(W-46,qy0);x.stroke();
  x.fillStyle="#e21b79";x.fillRect(W-48,qy0-2,4,4);}
 else if(hist.length>1){x.strokeStyle="rgba(226,27,121,0.82)";x.lineWidth=1.5;x.beginPath();
  for(i=0;i<hist.length;i++){var qx=8+i*((W-54)/Math.max(1,hist.length-1)),qy=yBot-Math.max(8,Math.min(82,hist[i][1]/maxB*74));
   i?x.lineTo(qx,qy):x.moveTo(qx,qy);}
  x.stroke();}
 var rv=(M.phy&&M.phy.vals)||[];
 if(HIST&&HIST.phy&&HIST.phy.length>rv.length)rv=HIST.phy.map(function(r){return r[1]});
 if(rv.length>1){
  var pW2=W-54,nB=Math.min(rv.length,124),bLo=[],bHi=[],bAv=[];
  for(i=0;i<nB;i++){
   var s0=Math.floor(i*rv.length/nB),s1=Math.max(s0+1,Math.floor((i+1)*rv.length/nB));
   var lo=1e9,hi=-1e9,sm=0,cnt=0;
   for(var j=s0;j<s1&&j<rv.length;j++){var v=rv[j];if(v<lo)lo=v;if(v>hi)hi=v;sm+=v;cnt++;}
   bLo.push(lo);bHi.push(hi);bAv.push(sm/Math.max(1,cnt));
  }
  function pyR(v){return Math.max(yTop+2,Math.min(yBot-2,yBot-((v+120)/80)*(yBot-yTop)));}
  x.fillStyle="rgba(45,204,211,0.22)";
  for(i=0;i<nB;i++){var bx=8+i*(pW2/Math.max(1,nB-1)),yHi=pyR(bHi[i]),yLo=pyR(bLo[i]);
   x.fillRect(bx-1,yHi,Math.max(2,pW2/nB),Math.max(1.5,yLo-yHi));}
  x.strokeStyle="#2dccd3";x.lineWidth=1.75;x.beginPath();
  for(i=0;i<nB;i++){var rx=8+i*(pW2/Math.max(1,nB-1)),ry=pyR(bAv[i]);
   i?x.lineTo(rx,ry):x.moveTo(rx,ry);}
  x.stroke();}
 x.font="700 10px 'JetBrains Mono',monospace";
 x.fillStyle="#9aa6bd";x.fillText("OSCILLOSCOPE · 0xB112",8,14);
 x.fillStyle="#e21b79";x.fillText("DIAG kB",372,14);
 x.fillStyle="#2dccd3";x.fillText("PHY RSSI",432,14);
 x.font="10px 'JetBrains Mono',monospace";x.fillStyle="#8c98b0";
 x.fillText("-40",W-36,yTop+3);x.fillText("-80",W-36,yMid+3);x.fillText("-120",W-38,yBot+3);}
function timeline(cons,alerts){var c=$("tlc"),x=c.getContext("2d"),W=1818,H=58;
 x.fillStyle="#050810";x.fillRect(0,0,W,H);
 var nowS=NOW/1000,tw=nowS-86400,i;
 function px(ts){return Math.max(56,Math.min(W-24,(ts-tw)/86400*(W-80)+56));}
 x.strokeStyle="#1a2234";x.beginPath();
 for(i=0;i<=24;i+=2){var gx=px(tw+i*3600);x.moveTo(gx+0.5,6);x.lineTo(gx+0.5,40);}x.stroke();
 x.fillStyle="#05080f";x.fillRect(0,0,56,H);
 x.strokeStyle="#1e273a";x.beginPath();x.moveTo(56.5,0);x.lineTo(56.5,H);x.stroke();
 x.fillStyle="#c2cce0";x.font="700 9px 'JetBrains Mono',monospace";x.fillText("24H",10,16);
 x.fillStyle="#e21b79";x.fillRect(10,25,5,5);x.fillStyle="#8c98b0";x.fillText("ALR",19,31);
 x.fillStyle="#2dccd3";x.fillRect(10,38,5,5);x.fillStyle="#8c98b0";x.fillText("RX",19,44);
 for(i=0;i<=24;i+=6){var lx=px(tw+i*3600);x.fillText(i===24?"NOW":("-"+(24-i)+"H"),i===24?lx-26:lx+4,53);}
 // Bucket alerts into 96 x 15-min slots so dense bursts stay crisp bars instead of smears
 var ab={};
 for(i=0;i<alerts.length;i++){var at=Date.parse(alerts[i].ts)/1000;if(isNaN(at)||at<tw)continue;
  var sl=Math.floor((at-tw)/900);ab[sl]=(ab[sl]||0)+1;}
 for(var slk in ab){var q=Math.min(W-30,px(tw+(parseInt(slk,10)+0.5)*900)),h=Math.min(18,5+ab[slk]*3);
  x.fillStyle="#e21b79";x.fillRect(q-3,24-h,6,h);}
 for(i=0;i<cons.length;i++){var p=px(seen[cons[i].key]);x.fillStyle="#2dccd3";x.fillRect(p-1,25,3,14);}
 if(HIST&&HIST.cellcounts){for(i=0;i<HIST.cellcounts.length;i++){var hc=HIST.cellcounts[i];
  var hq=px(hc[0]+1800);x.fillStyle="#009ca6";x.fillRect(hq-2,34,5,Math.min(7,2+hc[1]));}}
 var nx=px(nowS);x.strokeStyle="#ffffff";x.beginPath();x.moveTo(nx+0.5,4);x.lineTo(nx+0.5,42);x.stroke();}
function renderWifi(){var s=M.state||{},i;
 var rEl=document.querySelector("#v-wifi .h2 .r");
 if(rEl)rEl.textContent=(s.wifi_src||"wpa_ctrl")+" - "+(M.wifi||[]).length+" BSS observed";
 var cards=[["BLE",s.ble,"tracker rules armed"],["GNSS",s.gnss,"schema ready in rf.db"],["RTL-SDR",s.rtl_sdr,"hot-plug poll live"]];
 var ch="";for(i=0;i<cards.length;i++)ch+=stTile(cards[i][0],cards[i][1],null,cards[i][2]);
 $("sensorCards").innerHTML=ch;
 var w=M.wifi||[];
 var rows="";
 for(i=0;i<w.length;i++){var wf=w[i];
  var rss=(wf.rssi!=null)?wf.rssi:"-";
  var fq=(wf.mhz!=null?((wf.mhz>=3000?(wf.mhz/1000).toFixed(2)+" GHz":wf.mhz+" MHz")):"-")+" ch"+(wf.chan!=null?wf.chan:"?");
  rows+='<div class="row"><div class="ri">'+esc(wf.bssid)+'</div><div>'+esc(wf.ssid||"<hidden>")+'</div>'+
   '<div class="rf">'+fq+'</div><div class="rs">'+rss+(wf.rssi!=null?" dBm":"")+'</div>'+
   '<div class="dim">'+esc(wf.cipher||"-")+'</div><div class="rd">'+ago(wf.first)+'</div>'+
   '<div class="ro">'+ago(wf.last)+'</div></div>';}
 if(!rows)rows='<div class="quiet">NO BSS OBSERVED - ENVIRONMENT QUIET</div>';
 $("wifiRows").innerHTML=rows;}
function renderLte(){var s=M.state||{},i;
 var cells=s.lte_cells||[];
 var html="";
 for(i=0;i<cells.length;i++){var c=cells[i];
  var bd=bandOf(c.earfcn),fr=bandFreq(bd,c.earfcn);
  var mib=c.mib||{};
  html+='<div class="card" style="margin-bottom:14px"><div class="h2">PCI '+(c.pci!=null?c.pci:"?")+
   ' - EARFCN '+(c.earfcn!=null?c.earfcn:"?")+' ('+bd+(fr?" "+fr.dl+"/"+fr.ul+" MHz":"")+')</div>'+
   '<div class="kv"><div class="k">RSRP</div><div class="v">'+(c.rsrp!=null?c.rsrp+" dBm":"not decoded (SIM-less)")+'</div>'+
   '<div class="k">TAC</div><div class="v">'+esc(c.tac!=null?c.tac:"not decoded")+'</div>'+
   '<div class="k">MIB fingerprint</div><div class="v">'+(mib.dl_bw?("dl-BW "+mib.dl_bw+" / PHICH "+mib.phich+" / schedBR "+mib.sched_br+" / partEARFCN "+mib.part_earfcn):"no MIB yet")+'</div>'+
   '<div class="k">SOURCE</div><div class="v">'+esc(c.src||"diag")+'</div></div></div>';}
 if(!html)html='<div class="quiet">NO CELLS DECODED</div>';
 $("lteCells").innerHTML=html;
 var ring=M.ring||[];
 $("ringCount").textContent=ring.length+" files";
 var rl="";
 for(i=0;i<ring.length&&i<14;i++){var rf=ring[i];
  rl+='<div class="k">'+esc(typeof rf==="string"?rf:(rf.name||JSON.stringify(rf)))+'</div><div class="v">'+
   (typeof rf==="object"&&rf.size!=null?(rf.size/1048576).toFixed(1)+" MB":"")+'</div>';}
 $("ringList").innerHTML=rl||'<div class="k">-</div><div class="v">ring empty</div>';
 var pst=[["RRC logs parsed",s.rrc_logs_total],["MIB observations",s.mib_obs],["Paging msgs (win)",s.paging_win],
  ["DIAG bytes 15m",((s.lte_diag_bytes||0)/1024).toFixed(0)+" KB"],["SIM",s.lte_sim],["Bridge clients",s.bridge_clients]];
 var ds="";for(i=0;i<pst.length;i++)ds+='<div class="k">'+pst[i][0]+'</div><div class="v">'+esc(pst[i][1])+'</div>';
 $("decStats").innerHTML=ds;
 var c=$("phyBig"),x=c.getContext("2d");
 x.fillStyle="#000";x.fillRect(0,0,820,230);
 var rv=(M.phy&&M.phy.vals)||[];
 if(HIST&&HIST.phy&&HIST.phy.length>rv.length)rv=HIST.phy.map(function(r){return r[1]});
 if(rv.length>1){x.strokeStyle="#0a8a8e";x.lineWidth=2;x.beginPath();
  for(i=0;i<rv.length;i++){var rx=i*(810/Math.max(1,rv.length-1)),ry=220-Math.max(0,Math.min(200,(rv[i]+130)*1.8));
   i?x.lineTo(rx,ry):x.moveTo(rx,ry);}
  x.stroke();}
 else{x.fillStyle="#3c7a7c";x.font="16px 'JetBrains Mono'";x.fillText("no PHY samples yet",10,30);}}
function renderAlerts(){var w=M.watchdog||{},i;
 var rules=w.rules_active||[];
 var rl="";for(i=0;i<rules.length;i++)rl+='<span class="pill">'+esc(rules[i])+'</span>';
 $("rulesList").innerHTML=rl||'<div class="quiet dim">rules not reported</div>';
 $("haBox").innerHTML='<div class="k">last successful push</div><div class="v">'+
  (M.ha_ts?(ago(M.ha_ts)+" ago ("+new Date(M.ha_ts*1000).toISOString().slice(0,19)+"Z)"):"never")+'</div>'+
  '<div class="k">entities</div><div class="v">sensor.rfdeck_link (60s heartbeat) / sensor.rfdeck_alert (per alert)</div>';
 var alerts=w.alerts||[];
 var ah="";
 for(i=alerts.length-1;i>=0;i--){var a=alerts[i];
  var sc=(a.sev==="HIGH")?"HIGH":((a.sev==="INFO")?"INFO":"OTHER");
  ah+='<div class="alr sev-'+a.sev+'"><div class="at">'+esc(a.ts||"")+'</div>'+
   '<div class="ar"><span class="sevchip sev-'+sc+'chip">'+sc+'</span>'+esc(a.rule)+'</div>'+
   '<div class="dim">'+esc(a.data||a.key||"")+'</div></div>';}
 if(!ah)ah='<div class="quiet">NO ALERTS</div>';
 $("alertRows").innerHTML=ah;}
function renderFx(){var s=M.state||{},i;
 $("fxLegend").innerHTML='ring files SHA256-manifested in rf.db; nightly 00:00 CSV bundle with per-table hashes under /data/adb/edge-core/export/';
 if(!FXLOADED){loadExports();return;}
 var ex=FXEXPORTS||[];
 var html="";
 for(i=0;i<ex.length;i++){var e=ex[i];
  var tabs=e.tables||{};
  var links="";
  var _dt=window.deckToken?window.deckToken():"";
  for(var t in tabs){if(tabs.hasOwnProperty(t)){
   links+='<a class="btn sm" href="/api/exportfile?dir='+encodeURIComponent(e.dir)+'&table='+encodeURIComponent(t)+(_dt?'&deck_token='+encodeURIComponent(_dt):'')+'">'+t.toUpperCase()+
    ' ('+tabs[t][0]+')</a>';}}
  html+='<div class="card" style="margin-bottom:14px"><div class="h2">'+esc(e.dir)+'</div>'+links+'</div>';}
 if(!html)html='<div class="quiet">NO EXPORTS YET - run one above or wait for 00:00</div>';
 $("exportsList").innerHTML=html;}
var FXLOADED=false,FXEXPORTS=null;
function loadExports(){fetch("/api/exports").then(function(r){return r.json()}).then(function(d){
 FXEXPORTS=d.exports||[];FXLOADED=true;renderFx();}).catch(function(){});}
var ACTS=[
 ["baseline","BASELINE","re-arm the watchdog contact baseline (clears NEW flags)"],
 ["decode","DECODE NOW","force a decode pass over the ring"],
 ["selfpull","SELF-PULL","tablet fetches latest captures from i9"],
 ["export","EXPORT","snapshot CSV bundle + hash manifest"],
 ["reload_kiosk","RELOAD KIOSK","refresh the kiosk webview"],
 ["brightness","BRIGHTNESS +","raise screen brightness one step"],
 ["governor","GOVERNOR CYCLE","cycle cpufreq governor preset"],
 ["guard_toggle","BATTERY GUARD","toggle Stage1 battery guard"],
 ["webhook","TEST WEBHOOK","fire a test event to the HA webhook"]];
function act(a,label){fetch("/api/action",{method:"POST",headers:{"Content-Type":"application/json"},
 body:JSON.stringify({action:a})}).then(function(r){return r.json()}).then(function(d){
 toast(label+": "+(d.ok!==false?(d.msg||d.dir||"ok"):("ERR "+(d.err||"unknown"))));}).catch(function(e){toast(label+": network error "+e);});}
function toast(t){var el=$("toast");el.textContent=t;el.style.display="block";
 setTimeout(function(){el.style.display="none";},4200);}
function renderActs(){if($("actGrid").childNodes.length)return;
 var h="";for(var i=0;i<ACTS.length;i++){
  var cls=(ACTS[i][0]==="baseline")?"btn warn":"btn";
  h+='<div class="actcell"><span class="'+cls+'" data-a="'+ACTS[i][0]+'">'+ACTS[i][1]+'</span>'+
   '<div class="legend">'+ACTS[i][2]+'</div></div>';}
 $("actGrid").innerHTML=h;
 var g=$("actGrid");
 g.onclick=function(ev){var t=ev.target;
  while(t&&t!==g&&!t.getAttribute("data-a"))t=t.parentNode;
  if(t&&t.getAttribute("data-a"))act(t.getAttribute("data-a"),t.textContent);};
 $("btnExport").onclick=function(){act("export","EXPORT");};}
function renderFoot(s){$("fStats").innerHTML='<span class="k">UP</span> '+
 (t0?((NOW/1000-t0)/60).toFixed(0)+"m":"-")+' &nbsp; <span class="k">SEEN</span> '+
 Object.keys(seen).length+' &nbsp; <span class="k">MODE</span> '+esc(s.lte||"?");}
function setView(v){VIEW=v;var i,tabs=document.querySelectorAll(".tab");
 for(i=0;i<tabs.length;i++)tabs[i].className="tab"+(tabs[i].getAttribute("data-v")===v?" on":"");
 var vs=document.querySelectorAll(".view");
 for(i=0;i<vs.length;i++)vs[i].className="view"+(vs[i].id==="v-"+v?" on":"");
 if(v==="hud"&&!HUD_RAF)HUD_RAF=requestAnimationFrame(hudScopeLoop);
 if(v==="fx"){loadExports();drawFx2();}
 if(v==="field"){loadField();} if(v==="pres"){loadPres();} if(v==="graph"){loadGraph();}}
function connect(){
 var _dt=window.deckToken?window.deckToken():"";
 var _wsProto=(location.protocol==="https:")?"wss://":"ws://";
 try{ws=new WebSocket(_wsProto+(location.host||"127.0.0.1:8400")+"/ws"+(_dt?"?token="+encodeURIComponent(_dt):""))}catch(e){poll();return}
 ws.onmessage=function(ev){lastMsg=Date.now();IS_CACHED=false;try{M=JSON.parse(ev.data);
   if(!M.wifi)fetch("/api/wifi").then(function(r){return r.json()}).then(function(wf){M.wifi=wf;saveCache();render();});
   saveCache();render();}catch(e){}};
 ws.onclose=function(){lastMsg=0;window.WCL=(window.WCL||0)+1;
  if(window.WCL>=2){window.WCL=0;poll();return;}setTimeout(connect,2000)};}
function poll(){window.pollOn=1;
 fetch("/api/stage2").then(function(r){return r.json()}).then(function(d){
  M={state:d.state,watchdog:d.watchdog,wifi:d.wifi||[],ring:d.ring||[],mib:d.mib||null,
     paging:d.paging||null,phy:d.phy||null,ha_ts:d.ha_ts||null,
     cells_n:d.cells_n||0,gnss_n:d.gnss_n||0};
  lastMsg=Date.now();render();
  fetch("/api/wifi").then(function(r){return r.json()}).then(function(wf){M.wifi=wf;render()});
  setTimeout(poll,3000);
 }).catch(function(){setTimeout(poll,3000)});}
setTimeout(function(){fetch("/api/hist").then(function(r){return r.json()}).then(function(h){HIST=h;if(M)render()}).catch(function(){});},1600);
var tabsEl=document.querySelectorAll(".tab");
for(var ti=0;ti<tabsEl.length;ti++){
 (function(el){el.onclick=function(){setView(el.getAttribute("data-v"));};})(tabsEl[ti]);}
document.addEventListener("keydown",function(ev){
 var map={"1":"hud","2":"wifi","3":"lte","4":"alr","5":"fx","[":function(){tmSet(Math.min(1440,tmMinAgo()+5));},"]":function(){tmSet(Math.max(0,tmMinAgo()-5));},"l":tmLive,"7":"field","8":"pres","9":"graph","6":"act"};
 if(ev.key==="/"&&$("pal").style.display!=="block"){$("pal").style.display="block";$("palI").value="";palList("");$("palI").focus();return;}
 if(ev.key==="Escape"){closeDrawer();$("pal").style.display="none";return;}
 if($("pal").style.display==="block"||document.activeElement===$("palI")||document.activeElement===$("dwN"))return;
 if(map[ev.key])setView(map[ev.key]);
 else if(ev.key==="n")$("nightBtn").click();
 else if(ev.key==="e")$("eyeBtn").click();
 else if(ev.key==="s")$("sndBtn").click();});
var swX=null,swY=null;
document.addEventListener("touchstart",function(e){swX=e.touches[0].clientX;swY=e.touches[0].clientY;},{passive:true});
document.addEventListener("touchend",function(e){if(swX==null)return;
 var dx=e.changedTouches[0].clientX-swX,dy=e.changedTouches[0].clientY-swY;swX=null;
 if(Math.abs(dx)<80||Math.abs(dy)>Math.abs(dx))return;
 var order=["hud","wifi","lte","alr","fx","act"],ix=order.indexOf(VIEW);
 setView(order[(ix+(dx<0?1:order.length-1))%order.length]);},{passive:true});
// ===== Stage3 pro layer =====
var WATCH={},OCC={},PRES=0,HISTS={},SND=true,EYE=false,NIGHT=false,DRAWK=null,ALKNOWN={},DW=null;
var INS=null;
function fetchINS(){fetch("/api/insights").then(function(r){return r.json()}).then(function(d){
 if(d&&d.contacts){INS=d;narr();if(M)render();}}).catch(function(){});}
function narr(){if(!INS)return;var cs=INS.contacts,sent=[];
 var i,k;
 for(i=0;i<INS.arrivals.length&&i<4;i++){k=INS.arrivals[i];
  sent.push('<span class="nw">NEW</span> <b>'+esc(cs[k]?cs[k].label:k.slice(0,14))+'</b> appeared in the last 15 min');}
 for(i=0;i<INS.approaching.length&&i<4;i++){k=INS.approaching[i];
  if(Math.abs(cs[k].slope)<=20)sent.push('<span class="up">&#9650; APPROACHING</span> <b>'+esc(cs[k].label)+'</b> +'+cs[k].slope+' dB/h now '+cs[k].close+' dBm');}
 for(i=0;i<INS.receding.length&&i<3;i++){k=INS.receding[i];
  if(Math.abs(cs[k].slope)<=20)sent.push('<span class="dn">&#9660; RECEDING</span> <b>'+esc(cs[k].label)+'</b> '+cs[k].slope+' dB/h');}
 var q=0;for(k in cs){if(cs[k].last_ago>900&&cs[k].last_ago<5400)q++;}
 if(q)sent.push('<b>'+q+'</b> contact(s) went silent in the last hour');
 $("narr").innerHTML='<span class="ni-tag">INTEL</span>'+(sent.length?sent.join(' &nbsp;&middot;&nbsp; '):"AIRSPACE FLAT &middot; NO ARRIVALS, NO TRENDS");
 fetchINS.t=Date.now();}
function fXlbl(k){return k;}
function trMark(k){if(!INS||!INS.contacts[k])return "";var d=INS.contacts[k];
 if(d.slope>=0.4)return '<span class="tr tru">&#9650;'+d.slope+'</span>';
 if(d.slope<=-0.4)return '<span class="tr trd">&#9660;'+d.slope+'</span>';
 return '';}
function fm(){fetch("/api/meta").then(function(r){return r.json()}).then(function(d){
 WATCH={};for(var i=0;i<(d.watch||[]).length;i++)WATCH[d.watch[i]]=1;
 OCC=d.occ||{};PRES=d.presence_1h||0;
 if(DRAWK&&$("drawer").style.display==="block")openDrawer(DRAWK);}).catch(function(){});
 fetch("/api/hists").then(function(r){return r.json()}).then(function(h){HISTS=h;if(VIEW==="fx")drawFx2();if(M)render()}).catch(function(){});}
setTimeout(fetchINS,2200);
function fetchEST(){fetch("/api/estate").then(function(r){return r.json()}).then(function(d){
 if(!d)return;
 var b=d.battery_pct||0,bb=$("ebBatt");bb.textContent="BATT "+b+"%";bb.className="eb-c"+(b<=20?" warn":" ok");
 var ub=$("ebUsb");ub.textContent="USB "+(d.usb_online==="1"?"ON":"OFF");ub.className="eb-c"+(d.usb_online==="1"?" ok":" warn");
 var db=$("ebDaemon");db.textContent="DAEM "+d.daemons_up+"/"+d.daemons_total;db.className="eb-c"+(d.daemons_up===d.daemons_total?" ok":" warn");
 var rf=$("ebDb");rf.textContent="RFDB "+Math.round((d.rfdb_bytes||0)/1048576)+"MB";rf.className="eb-c";
 var al=$("ebAlr");al.textContent="ALERTS "+(d.alerts_n||0);al.className="eb-c"+((d.alerts_n||0)>0?" warn":" ok");
 var up=$("ebUp"),s=Math.round(d.uptime_s||0);up.textContent="UPTIME "+Math.floor(s/3600)+"h"+Math.floor((s%3600)/60)+"m";up.className="eb-c";
 var mc=$("ebMac");
 if(d.mac&&d.mac.brain==="ok"){var age=Math.round((d.ts-d.mac.ts)/60);mc.textContent="MAC BRAIN OK · SYNC "+age+"m";mc.className="eb-c"+(age>30?" warn":" ok");}
 else if(d.mac){var age2=Math.round((d.ts-d.mac.ts)/60);mc.textContent="MAC STALE "+age2+"m";mc.className="eb-c warn";}
 else{mc.textContent="MAC --";mc.className="eb-c warn";}
}).catch(function(){})}
setInterval(fetchEST,10000);fetchEST();
function drawHeat(){fetch("/api/heat").then(function(r){return r.json()}).then(function(d){
 var cv=$("heatC");if(!cv)return;var g=cv.getContext("2d");var W=cv.width,H=cv.height;
 g.clearRect(0,0,W,H);g.fillStyle="#05080f";g.fillRect(0,0,W,H);
 var chans=d.chans||[],grid=d.grid||{},nb=Math.max(1,Math.round((d.ts-d.t0)/(d.bucket||300)));
 if(!chans.length){var h0=$("heatMeta");if(h0)h0.textContent="NO CHANNEL DATA";return;}
 var labW=52,rowH=Math.floor((H-8)/chans.length),colW=Math.max(2,Math.floor((W-labW-10)/nb));
 var peak=1,ci,b,ci2;
 for(ci=0;ci<chans.length;ci++){var arr0=grid[chans[ci]]||[];for(b=0;b<arr0.length;b++)if(arr0[b]>peak)peak=arr0[b];}
 g.font="9px Menlo,monospace";
 for(ci=0;ci<chans.length;ci++){
  var y=4+ci*rowH;
  g.fillStyle="#98a2b6";g.fillText("CH "+chans[ci],2,y+rowH-4);
  var arr=grid[chans[ci]]||[];
  for(b=0;b<arr.length;b++){
   var v=arr[b];if(!v)continue;
   var t=Math.min(1,v/peak),r2,g2,b3,u;
   if(t<0.5){u=t/0.5;r2=Math.round(45*u);g2=Math.round(156+48*u);b3=Math.round(166+45*u);}
   else{u=(t-0.5)/0.5;r2=Math.round(45+181*u);g2=Math.round(204-177*u);b3=Math.round(211-90*u);}
   g.fillStyle="rgb("+r2+","+g2+","+b3+")";
   g.fillRect(labW+4+b*colW,y+2,colW-1,rowH-4);
  }
 }
 var hm=$("heatMeta");if(hm)hm.textContent="6H · "+nb+" BUCKETS · PEAK "+peak+" CONTACTS/BUCKET";
}).catch(function(){})}
setInterval(drawHeat,60000);setTimeout(drawHeat,2500);
function fmtDur(s){if(s>=86400)return Math.floor(s/86400)+"d"+Math.floor((s%86400)/3600)+"h";if(s>=3600)return Math.floor(s/3600)+"h"+Math.floor((s%3600)/60)+"m";return Math.floor(s/60)+"m";}
function drawFP(){fetch("/api/atlas").then(function(r){return r.json()}).then(function(rows){
 var grid=$("fpGrid");if(!grid||!rows||!rows.length)return;
 var html="",i,d;
 for(i=0;i<rows.length;i++){d=rows[i];
  html+='<div class="fp-card'+(d.probe_only?" probe":"")+'">';
  html+='<div class="fp-id">'+esc(d.label||d.ssid||(d.probe_only?"PROBE-ONLY":"(hidden ssid)"))+'</div>';
  html+='<div class="fp-mac">'+d.bssid+' · OUI '+d.oui+'</div>';
  html+='<div class="fp-row">CH <b>'+(d.chan==null?"--":d.chan)+'</b> · RSSI <b>'+(d.rssi==null?"--":d.rssi)+'dBm</b></div>';
  html+='<div class="fp-row">DWELL <b>'+fmtDur(d.dwell_s)+'</b> · HIST <b>'+d.hist_n+'</b> · SIGHTS <b>'+d.sight_n+'</b></div>';
  html+='</div>';}
 grid.innerHTML=html;
 var fm=$("fpMeta");if(fm)fm.textContent=rows.length+" fingerprints · probe-only outlined hot";
}).catch(function(){})}
setInterval(drawFP,60000);setTimeout(drawFP,3000);
function drawLTETruth(){fetch("/api/lte_truth").then(function(r){return r.json()}).then(function(d){
 var cv=$("lteC");if(!cv)return;var g=cv.getContext("2d");var W=cv.width,H=cv.height;
 g.clearRect(0,0,W,H);g.fillStyle="#05080f";g.fillRect(0,0,W,H);
 var cells=d.cells||[];var nb=144;
 g.font="9px Menlo,monospace";
 if(!cells.length){var m0=$("lteTruthMeta");if(m0)m0.textContent="NO CELL DATA 24H";
  var kv0=$("lteTruthKv");if(kv0)kv0.innerHTML="<div>SIM: <b>"+(d.sim||"ABSENT")+"</b></div>";return;}
 var labW=110,rowH=Math.floor((H-26)/cells.length),colW=Math.max(2,Math.floor((W-labW-10)/nb));
 var t0=d.hours?d.hours*3600:86400; var now=(d.cells[0]?0:0);
 for(var ci=0;ci<cells.length;ci++){
  var y=4+ci*rowH;
  g.fillStyle="#98a2b6";g.fillText("PCI "+cells[ci].pci+" E"+cells[ci].earfcn,2,y+rowH-4);
  for(var hi=0;hi<nb;hi++){
   var bt=0;var c0=cells[ci];
   // hit buckets computed client-side from first/last spread is coarse; use n density
   bt=0;
  }
  // draw density blocks: spread hits between first and last
  var f=cells[ci].first,l=cells[ci].last,n=cells[ci].n;
  if(l>f){var b0=Math.max(0,Math.floor(nb*(1-(l-(l-f))/ (d.hours*3600||1))));}
  // simpler: bucket hits by count over [first,last] window
  var span=l-f;var drawn=0;
  for(var b=0;b<nb && drawn<n;b++){
   var ts=t0?0:0;
   var frac=(b/(nb-1));
   var tspan=f+frac*(span||1);
   // map absolute ts to bucket: need absolute now; use lteTruthMeta ts via d? fallback:
  }
  // final simple render: contiguous block from first->last with alpha by density
  var absNow=Math.round((d.cells[ci]?d.cells[ci].last:0));
  var startB=Math.floor((absNow-f)/( (d.hours*3600) || 1 )*nb);
  var endB=Math.floor((absNow-l)/( (d.hours*3600) || 1 )*nb);
  if(startB<0)startB=0;
  g.fillStyle= ci===0 ? "#2dccd3" : "#009CA6";
  g.fillRect(labW+4+Math.min(startB,endB)*colW,y+2,Math.max(colW,Math.abs(endB-startB)*colW),rowH-4);
 }
 var m1=$("lteTruthMeta");if(m1)m1.textContent="24H · "+cells.length+" PCI TRACED · SIM "+(d.sim||"ABSENT");
 var kv=$("lteTruthKv");
 if(kv){var h="";var m=d.mib||{};
  h+="<div>SIM: <b>"+(d.sim||"ABSENT")+"</b> · MIB: <b>"+(m.dl_bw||"?")+" / phich "+(m.phich||"?")+"</b> · MIB_TS "+(d.mib_ts?new Date(d.mib_ts*1000).toISOString().slice(11,19):"--")+"Z</div>";
  for(var i=0;i<cells.length;i++)h+="<div>PCI <b>"+cells[i].pci+"</b> EARFCN <b>"+cells[i].earfcn+"</b> HITS <b>"+cells[i].n+"</b> FIRST "+new Date(cells[i].first*1000).toISOString().slice(5,16).replace("T"," ")+" LAST "+new Date(cells[i].last*1000).toISOString().slice(5,16).replace("T"," ")+"</div>";
  kv.innerHTML=h;}
}).catch(function(){})}
setInterval(drawLTETruth,60000);setTimeout(drawLTETruth,3500);
window.ACKS={};
function fetchACKS(){fetch("/api/acks").then(function(r){return r.json()}).then(function(d){window.ACKS=d||{};if(window.M)render();}).catch(function(){})}
function postAck(id,st){fetch("/api/ack",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id:id,state:st})}).then(function(r){return r.json()}).then(function(d){if(d.ok){window.ACKS=d.acks||window.ACKS;if(window.M)render();}}).catch(function(){})}
(function(){var ab=document.getElementById("alrBox");if(ab)ab.addEventListener("click",function(ev){var t=ev.target;var cn=t.className||"";if(cn.indexOf("alr-act")<0)return;postAck(t.getAttribute("data-id"),t.getAttribute("data-st"));});})();
setTimeout(fetchACKS,1500);
function drawVault(){fetch("/api/vault").then(function(r){return r.json()}).then(function(rows){
 var el=$("vaultRows");if(!el)return;
 if(!rows||!rows.length){el.innerHTML='<div class="quiet">NO MANIFEST ENTRIES</div>';return;}
 var h="",i,d;
 for(i=0;i<rows.length&&i<40;i++){d=rows[i];
  h+='<div style="display:flex;align-items:center;padding:2px 0;border-bottom:1px solid #10151f">'+
   '<span style="flex:1;color:#98a2b6">'+esc(d.name)+'</span>'+
   '<span style="width:70px;color:#5f6a80">'+Math.round(d.size/1024)+'KB</span>'+
   '<span style="width:110px;color:#5f6a80">'+d.sha.slice(0,12)+'…</span>'+
   '<span class="alr-act" data-vname="'+esc(d.name)+'" data-vsha="'+d.sha+'">VERIFY</span>'+
   '<span class="alr-state" id="vv_'+i+'"></span></div>';}
 el.innerHTML=h;
 var vm=$("vaultMeta");if(vm)vm.textContent=rows.length+" entries · sha256 re-verify";
});}
(function(){var el=document.getElementById("vaultRows");if(el)el.addEventListener("click",function(ev){
 var t=ev.target;var cn=t.className||"";if(cn.indexOf("alr-act")<0)return;
 var nm=t.getAttribute("data-vname"),sh=t.getAttribute("data-vsha");
 fetch("/api/verify",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name:nm,sha:sh})})
  .then(function(r){return r.json()}).then(function(d){
   var row=t.parentNode? t.parentNode.querySelector(".alr-state"):null;
   var idOk=d.ok?"OK":"MISMATCH";
   if(t.parentNode){var sp=t.parentNode.querySelector('[id^="vv_"]');if(sp){sp.textContent=idOk;sp.style.color=d.ok?"#2dccd3":"#e21b79";}}
  }).catch(function(){});});})();
(function(){var b=document.getElementById("alrExport");if(b)b.addEventListener("click",function(){
 fetch("/api/alerts_export").then(function(r){return r.json()}).then(function(d){
  var blob=new Blob([JSON.stringify(d,null,1)],{type:"application/json"});
  var a=document.createElement("a");a.href=URL.createObjectURL(blob);
  a.download="alerts_ledger_"+Math.round(Date.now()/1000)+".json";
  document.body.appendChild(a);a.click();document.body.removeChild(a);
 }).catch(function(){});});})();
setTimeout(function(){if(VIEW==="fx")drawVault();},2000);
var _setViewOld=setView;
setView=function(v){_setViewOld(v);if(v==="fx")drawVault();if(v==="act")drawACTLog();if(v==="field")drawFPProv();if(v==="pres")drawPresLedger();if(v==="graph")drawSigLab(true);};
function drawPresLedger(){
 var el=$("presLedger");if(!el)return;
 var cs=(window.INS&&window.INS.contacts)||{};
 var tracked=0,labeled=0,here=0,silent=0,rows=[];
 for(var k in cs){var c=cs[k];tracked++;if(c.label)labeled++;
  if(c.last_ago<=120)here++;if(c.last_ago>900&&c.last_ago<5400)silent++;
  rows.push([k,c]);}
 rows.sort(function(a,b){return (b[1].n||0)-(a[1].n||0);});
 var h='<div>TRACKED <b>'+tracked+'</b> · LABELED <b>'+labeled+'</b> · HERE NOW <b>'+here+'</b> · SILENT 15-90m <b>'+silent+'</b></div>';
 for(var i=0;i<rows.length&&i<14;i++){var k2=rows[i][0],c2=rows[i][1];
  h+='<div style="display:flex;padding:2px 0;border-bottom:1px solid #10151f">'+
   '<span style="flex:1;color:#e8ecf4">'+esc(c2.label||k2.slice(2,16))+'</span>'+
   '<span style="width:60px;color:#98a2b6">n '+c2.n+'</span>'+
   '<span style="width:70px;color:#98a2b6">dwell '+c2.dwell_h+'h</span>'+
   '<span style="width:70px;color:#5f6a80">last '+ago(c2.last_ago)+'</span>'+
   '<span style="width:60px;color:'+(c2.label?"#2dccd3":"#5f6a80")+'">'+(c2.label?"LABELED":"--")+'</span></div>';}
 el.innerHTML=h;
 var m=$("presLedgerMeta");if(m)m.textContent=tracked+" tracked · "+labeled+" labeled";
}
function drawSigLab(refill){
 var sel=$("sigSel");if(!sel)return;
 var ks=Object.keys(window.HISTS||{});
 var k0=sel.value;
 var stale=(refill||sel.options.length!==ks.length||(k0&&!window.HISTS[k0]));
 if(stale){
  var h='<option value="">-- select contact --</option>';
  for(var i=0;i<ks.length;i++){
   var lb=(window.INS&&window.INS.contacts&&window.INS.contacts[ks[i]]&&window.INS.contacts[ks[i]].label)||ks[i].slice(2,16);
   h+='<option value="'+ks[i]+'">'+esc(lb)+'</option>';}
  sel.innerHTML=h;
  sel.onchange=function(){drawSigLab(false);};
  if(sel.selectedIndex<1&&ks.length)sel.selectedIndex=1;
 }
 var k=sel.value;var cv=$("sigC");if(!cv)return;
 var g=cv.getContext("2d"),W=cv.width,H=cv.height;
 g.clearRect(0,0,W,H);g.fillStyle="#030611";g.fillRect(0,0,W,H);
 if(!k||!(window.HISTS||{})[k]){
  var m=$("sigMeta");if(m)m.textContent="pick a contact · full RSSI history";return;}
 var pts=window.HISTS[k];if(!pts||pts.length<2){var m2=$("sigMeta");if(m2)m2.textContent=k+" · no series";return;}
 var t0=pts[0][0],t1=pts[pts.length-1][0],rmin=0,rmax=-200,i,p;
 for(i=0;i<pts.length;i++){if(pts[i][1]<rmin)rmin=pts[i][1];if(pts[i][1]>rmax)rmax=pts[i][1];}
 if(rmax<=rmin)rmax=rmin+1;
 var pad=30;
 g.strokeStyle="#2dccd3";g.lineWidth=1.5;g.beginPath();
 for(i=0;i<pts.length;i++){p=pts[i];
  var x=pad+((p[0]-t0)/Math.max(1,(t1-t0)))*(W-2*pad);
  var y=pad+((rmax-p[1])/(rmax-rmin))*(H-2*pad);
  if(i===0)g.moveTo(x,y);else g.lineTo(x,y);}
 g.stroke();
 g.font="10px Menlo,monospace";g.fillStyle="#98a2b6";
 g.fillText("max "+rmax+"dBm",4,12);g.fillText("min "+rmin+"dBm",4,H-6);
 g.fillText(new Date(t0*1000).toISOString().slice(5,16),pad,H-6);
 g.fillText(new Date(t1*1000).toISOString().slice(5,16),W-140,H-6);
 var lb3=(window.INS&&window.INS.contacts&&window.INS.contacts[k]&&window.INS.contacts[k].label)||k;
 var m3=$("sigMeta");if(m3)m3.textContent=lb3+" · "+pts.length+" samples · "+rmin+".."+rmax+"dBm";
}
setInterval(drawPresLedger,60000);
setInterval(function(){if(VIEW==="graph")drawSigLab(false);},30000);
function drawACTLog(){fetch("/api/actlog").then(function(r){return r.json()}).then(function(rows){
 var el=$("actLog");if(!el)return;
 if(!rows||!rows.length){el.innerHTML='<div class="quiet">NO RECEIPTS YET</div>';
  var m0=$("actLogMeta");if(m0)m0.textContent="every action logged with outcome";return;}
 var h="",i,d;
 for(i=rows.length-1;i>=0&&i>rows.length-20;i--){d=rows[i];
  var ok=d.result&&d.result.ok;
  h+='<div style="display:flex;padding:2px 0;border-bottom:1px solid #10151f">'+
   '<span style="width:70px;color:#5f6a80">'+ago(d.ts)+'</span>'+
   '<span style="width:120px;color:#e8ecf4">'+esc(String(d.action))+'</span>'+
   '<span style="width:50px;color:'+(ok?"#2dccd3":"#e21b79")+'">'+(ok?"OK":"FAIL")+'</span>'+
   '<span style="flex:1;color:#98a2b6">'+esc(JSON.stringify(d.result||{}).slice(0,60))+'</span></div>';}
 el.innerHTML=h;
 var m1=$("actLogMeta");if(m1)m1.textContent=rows.length+" receipts · newest first";
}).catch(function(){})}
setTimeout(drawACTLog,2500);
function drawFPProv(){fetch("/api/field_prov").then(function(r){return r.json()}).then(function(d){
 var el=$("fpProv");if(!el)return;
 var h='<div>FIXES <b>'+d.fix_n+'</b> · NOFIX STREAK <b>'+d.streak+'</b> ('+d.nofix_n+' total) · LAST FIX '+(d.last_fix_ts?new Date(d.last_fix_ts*1000).toISOString().slice(0,19).replace("T"," ")+"Z":"NEVER")+'</div>';
 h+='<div>EVIDENCE: RINGS <b>'+d.ring_n+'</b> · TALKS <b>'+d.talk_n+'</b> · ALERTS <b>'+d.alerts_n+'</b> · vault re-verify on FX tab</div>';
 el.innerHTML=h;
 var m=$("fpProvMeta");if(m)m.textContent=d.fix_n?"GPS FIXES PROVEN":"NO GPS FIX EVER — HONEST NOFIX RECORD";
}).catch(function(){})}
setInterval(drawFPProv,60000);setTimeout(drawFPProv,3000);
setInterval(fm,30000);fm();setInterval(fetchINS,60000);
function sparkSvg(k){if(!k)return '';var pts=HISTS[k]||[];
 if(pts.length<2)return '<svg class="spkg" viewBox="0 0 60 16"><line x1="0" y1="12" x2="60" y2="12" stroke="#1d2436" stroke-width="1"/></svg>';
 var n=pts.length,step=Math.max(1,Math.floor(n/20)),coords=[],mn=-105,mx=-35,lastV=-90;
 for(var i=0;i<n;i+=step){var v=pts[i][1];lastV=v;var x=(i/(n-1))*58+1,y=14-Math.max(0,Math.min(1,(v-mn)/(mx-mn)))*12;coords.push(x.toFixed(1)+','+y.toFixed(1));}
 var col=lastV>-62?'#2dccd3':lastV>-80?'#009ca6':'#525d73';
 return '<svg class="spkg" viewBox="0 0 60 16"><polyline fill="none" stroke="'+col+'" stroke-width="1.4" points="'+coords.join(' ')+'"/></svg>';}
var HUD_CONS=[],HUD_HOVER=null,HUD_PEAKS=[],HUD_WF=null,HUD_RAF=0;
function scopeX(mhz,W){if(mhz<2380){var t=Math.max(0,Math.min(1,(mhz-700)/1950));return 52+t*(W*0.24-60);}
 if(mhz<=2500){var t2=Math.max(0,Math.min(1,(mhz-2400)/85));return W*0.26+t2*(W*0.30);}
 var t3=Math.max(0,Math.min(1,(mhz-5150)/750));return W*0.58+t3*(W*0.40-20);}
function updateHudScope(cons){HUD_CONS=cons||[];
 var sm=$("scopeMeta"),pk=-120;
 for(var i=0;i<HUD_CONS.length;i++)if(HUD_CONS[i].sig!=null&&HUD_CONS[i].sig>pk)pk=HUD_CONS[i].sig;
 if(sm)sm.innerHTML='700 MHz &ndash; 5.88 GHz &middot; <b>'+HUD_CONS.length+'</b> ACTIVE CARRIERS &middot; PEAK <b>'+(pk>-120?(pk+' dBm'):'FLOOR')+'</b>';
 if(!HUD_RAF)HUD_RAF=requestAnimationFrame(hudScopeLoop);}
var HUD_BINS=120,HUD_R=[],HUD_PK=[],HUD_FRM=0;
for(var _hb=0;_hb<HUD_BINS;_hb++)HUD_PK.push(0);
for(var _hr=0;_hr<12;_hr++){var _rr=[];for(var _hb2=0;_hb2<HUD_BINS;_hb2++)_rr.push(0);HUD_R.push(_rr);}
function hudMapBin(mhz){if(mhz<2380)return Math.max(2,Math.min(28,Math.round((mhz-700)/1950*26)+2));
 if(mhz<=2500)return Math.max(32,Math.min(68,Math.round((mhz-2400)/85*36)+32));
 return Math.max(72,Math.min(HUD_BINS-4,Math.round((mhz-5150)/750*(HUD_BINS-76))+72));}
function hudScopeLoop(){if(VIEW!=="hud"){HUD_RAF=0;return;}
 var c=$("hudScopeC");if(!c){HUD_RAF=0;return;}
 HUD_FRM++;var x=c.getContext("2d"),W=1818,H=404,SH=332,WH=H-SH-2,now=Date.now()*0.001;
 var pL=56,pR=W-18,pW=pR-pL,bd1=pL+(30/(HUD_BINS-1))*pW,bd2=pL+(70/(HUD_BINS-1))*pW;
 if(!HUD_WF||HUD_WF.height!==WH){HUD_WF=document.createElement("canvas");HUD_WF.width=W;HUD_WF.height=WH;var w0=HUD_WF.getContext("2d");w0.fillStyle="#000000";w0.fillRect(0,0,W,WH);}
 x.fillStyle="#000000";x.fillRect(0,0,W,SH);
 // Top precision ruler ticks + real band dividers (zero decorative unaligned grid)
 x.strokeStyle="rgba(168,180,202,0.26)";x.lineWidth=1;x.beginPath();
 for(var tk=0;tk<=60;tk++){var tx0=pL+(tk/60)*pW,th=(tk%5===0)?7:3;x.moveTo(tx0+0.5,0);x.lineTo(tx0+0.5,th);}x.stroke();
 x.strokeStyle="rgba(148,163,192,0.28)";x.beginPath();
 x.moveTo(bd1+0.5,0);x.lineTo(bd1+0.5,SH);x.moveTo(bd2+0.5,0);x.lineTo(bd2+0.5,SH);x.stroke();
 // Build live 120-bin spectrum vector from real HUD_CONS emitters (organic thermal noise + Gaussian carrier skirts)
 var cur=[],i,nsSeed=Math.floor(now*12);
 for(i=0;i<HUD_BINS;i++){var h0=Math.sin(i*12.9898+nsSeed*78.233)*43758.5453;cur.push(1.4+(h0-Math.floor(h0))*1.9);}
 var peaks=[],baseNear=SH-28,baseFar=74,peakH=236;
 for(i=0;i<HUD_CONS.length;i++){var c0=HUD_CONS[i];if(c0.sig==null||c0.sig<=-200)continue;
  var bn=hudMapBin(c0.mhz||2437),amp=Math.max(4,Math.min(100,c0.sig+110));
  for(var dk=-5;dk<=5;dk++){var idx=bn+dk;if(idx>=0&&idx<HUD_BINS){cur[idx]=Math.max(cur[idx],amp*Math.exp(-(dk*dk)/5.2));}}
  var px=pL+(bn/(HUD_BINS-1))*pW,py=baseNear-(amp*peakH/100);
  var hot=!!(WATCH[c0.skey]||HUD_HOVER===c0.skey);
  peaks.push({c:c0,x:px,y:py,bn:bn,bw:16,hot:hot,sig:c0.sig});}
 peaks.sort(function(a,b){return b.sig-a.sig;});
 HUD_PEAKS=peaks;
 for(i=0;i<HUD_BINS;i++){if(cur[i]>HUD_PK[i])HUD_PK[i]=cur[i];else HUD_PK[i]=Math.max(cur[i],HUD_PK[i]-0.08);}
 if(HUD_FRM%4===0){HUD_R.unshift(cur);if(HUD_R.length>8)HUD_R.pop();}
 // Exact linear 25 dB/div calibrated axis (-10 to -110 dBm = 100 dB span) + crisp dBm reference gridlines
 x.font="700 10px 'JetBrains Mono',monospace";
 var dbM=[["-10",baseNear-peakH],["-35",baseNear-peakH*0.75],["-60",baseNear-peakH*0.50],["-85",baseNear-peakH*0.25],["-110",baseNear]];
 for(var di=0;di<dbM.length;di++){var dy=dbM[di][1];
  x.strokeStyle="rgba(255,255,255,0.085)";x.beginPath();x.moveTo(pL,dy+0.5);x.lineTo(pR,dy+0.5);x.stroke();
  x.strokeStyle="rgba(168,180,202,0.55)";x.beginPath();x.moveTo(pL-6,dy+0.5);x.lineTo(pL,dy+0.5);x.stroke();
  x.fillStyle="#b2bdd2";x.fillText(dbM[di][0],14,dy+3);}
 // 2.5D Perspective RF Terrain Horizon (8 discrete stepped slices, clean floor separation)
 x.save();x.beginPath();x.rect(pL,28,pW,SH-48);x.clip();
 var pIn=84,tierAl=[0.98,0.44,0.34,0.26,0.20,0.15,0.11,0.08];
 x.strokeStyle="rgba(45,204,211,0.14)";x.lineWidth=1;x.beginPath();
 x.moveTo(pL,baseNear);x.lineTo(pL+pIn,baseFar);
 x.moveTo(pR,baseNear);x.lineTo(pR-pIn,baseFar);
 x.moveTo(bd1,baseNear);x.lineTo(pL+pIn+(30/(HUD_BINS-1))*(pW-pIn*2),baseFar);
 x.moveTo(bd2,baseNear);x.lineTo(pL+pIn+(70/(HUD_BINS-1))*(pW-pIn*2),baseFar);
 x.stroke();
 var hDen=Math.max(1,HUD_R.length-1);
 for(var ri=HUD_R.length-1;ri>=0;ri--){
  var depth=ri/hDen,yBase=baseNear-depth*(baseNear-baseFar);
  var inset=depth*pIn,mL=pL+inset,span=pW-inset*2,row=HUD_R[ri],scaleH=(1-depth*0.50)*peakH;
  x.beginPath();
  for(var bi3=0;bi3<HUD_BINS;bi3++){var rx=mL+(bi3/(HUD_BINS-1))*span,ry=yBase-row[bi3]*scaleH/100;
   if(bi3===0)x.moveTo(rx,ry);else x.lineTo(rx,ry);}
  x.lineTo(mL+span,SH);x.lineTo(mL,SH);x.closePath();x.fillStyle="#000000";x.fill();
  x.beginPath();
  for(var bi4=0;bi4<HUD_BINS;bi4++){var rx2=mL+(bi4/(HUD_BINS-1))*span,ry2=yBase-row[bi4]*scaleH/100;
   if(bi4===0)x.moveTo(rx2,ry2);else x.lineTo(rx2,ry2);}
  var al=tierAl[Math.min(ri,tierAl.length-1)];
  x.strokeStyle="rgba(45,204,211,"+al.toFixed(2)+")";x.lineWidth=(ri===0)?2:1;x.stroke();}
 // Crisp white 1px peak-hold caps on front trace
 x.fillStyle="rgba(255,255,255,0.88)";
 for(i=0;i<HUD_BINS;i++)if(HUD_PK[i]>14){x.fillRect(pL+(i/(HUD_BINS-1))*pW-2,baseNear-(HUD_PK[i]*peakH/100)-2,4,2);}
 x.restore();
 // Real emitter vertical leader stems + dark callout boxes (unified baseline, generous right inset, deduped tags)
 var placed=[],lblCount=0,usedTag={};
 for(i=0;i<peaks.length&&lblCount<6;i++){var p2=peaks[i];
  if((p2.c.id==="<hidden>"||!p2.c.id)&&!p2.hot)continue;
  var overlap=false;for(var pi=0;pi<placed.length;pi++)if(Math.abs(placed[pi]-p2.x)<210){overlap=true;break;}
  if(overlap&&!p2.hot)continue;placed.push(p2.x);lblCount++;
  var ey=Math.max(66,p2.y),ty=30;
  var rawTag=String(p2.c.id).slice(0,12);
  var bandTag=p2.c.mhz>=5000?" 5G":(p2.c.mhz>=2400?" 2G":"");
  var tag=usedTag[rawTag]?(rawTag+bandTag):rawTag;usedTag[rawTag]=1;
  var tw=136;
  var flipL=(p2.x+12+tw>pR-24);
  var tx=flipL?(p2.x-tw-12):(p2.x+12);
  tx=Math.max(pL+12,Math.min(pR-tw-24,tx));
  x.strokeStyle=p2.hot?"#e21b79":"rgba(45,204,211,0.82)";x.lineWidth=1;
  x.beginPath();x.moveTo(p2.x+0.5,ey-4);x.lineTo(p2.x+0.5,ty+14);x.lineTo(flipL?(tx+tw):tx,ty+14);x.stroke();
  x.fillStyle=p2.hot?"#e21b79":"#ffffff";x.fillRect(p2.x-2,ey-2,4,4);
  x.fillStyle=p2.hot?"#e21b79":"#0a101d";x.fillRect(tx,ty,tw,28);
  x.strokeStyle=p2.hot?"#e21b79":"#25324a";x.strokeRect(tx+0.5,ty+0.5,tw-1,27);
  x.font="700 10px 'JetBrains Mono',monospace";x.fillStyle=p2.hot?"#ffffff":"#f0f4fa";x.fillText(tag,tx+7,ty+12);
  x.fillStyle=p2.hot?"#ffffff":"#2dccd3";x.fillText(p2.sig+" dBm",tx+7,ty+24);}
 // Sweeping frequency cursor anchored directly to its frequency chip
 var su=(now*0.07)%1,sx=pL+su*pW,sBin=Math.round(su*(HUD_BINS-1));
 var sMhz=sBin<30?(700+sBin/30*1900):sBin<70?(2400+(sBin-30)/40*85):(5150+(sBin-70)/50*735);
 var mTxt=(sMhz>=3000?(sMhz/1000).toFixed(2)+" GHz":Math.round(sMhz)+" MHz"),mxB=Math.max(pL+4,Math.min(pR-90,sx-42));
 x.strokeStyle="rgba(45,204,211,0.34)";x.lineWidth=1;x.beginPath();x.moveTo(sx+0.5,25);x.lineTo(sx+0.5,SH-20);x.stroke();
 x.fillStyle="#0b1120";x.fillRect(mxB,10,84,15);x.strokeStyle="#2dccd3";x.strokeRect(mxB+0.5,10.5,83,14);
 x.fillStyle="#ffffff";x.font="700 9px 'JetBrains Mono',monospace";x.fillText(mTxt,mxB+12,20);
 x.font="700 10px 'JetBrains Mono',monospace";x.fillStyle="#b4bfd4";
 x.fillText("BAND A · LTE 700-2600 MHz",pL+10,SH-7);
 x.fillText("BAND B · ISM 2.40-2.48 GHz",bd1+10,SH-7);
 x.fillText("BAND C · U-NII 5.15-5.88 GHz",bd2+10,SH-7);
 // Compact live frequency-locked waterfall ribbon below 2.5D terrain
 var wx=HUD_WF.getContext("2d");
 wx.drawImage(HUD_WF,0,0,W,WH-1,0,1,W,WH-1);
 wx.fillStyle="#000000";wx.fillRect(0,0,W,1);
 for(i=0;i<peaks.length;i++){var p3=peaks[i],al3=Math.max(0.22,Math.min(0.95,(p3.sig+110)/95));
  wx.fillStyle=p3.hot?("rgba(226,27,121,"+al3.toFixed(2)+")"):("rgba(45,204,211,"+al3.toFixed(2)+")");
  wx.fillRect(Math.round(p3.x-7),0,14,1);}
 x.fillStyle="#1a2234";x.fillRect(0,SH,W,2);x.drawImage(HUD_WF,0,SH+2);
 x.fillStyle="#05080f";x.fillRect(0,SH+2,pL,WH);
 x.strokeStyle="#1e273a";x.beginPath();x.moveTo(pL+0.5,SH+2);x.lineTo(pL+0.5,H);x.moveTo(bd1+0.5,SH+2);x.lineTo(bd1+0.5,H);x.moveTo(bd2+0.5,SH+2);x.lineTo(bd2+0.5,H);x.stroke();
 x.fillStyle="#c2cce0";x.font="700 9px 'JetBrains Mono',monospace";
 x.fillText("WF",10,SH+24);x.fillStyle="#7e8aa3";x.fillText("10s",10,SH+38);
 HUD_RAF=requestAnimationFrame(hudScopeLoop);}
(function(){var sc=$("hudScopeC");if(!sc)return;
 sc.onmousemove=function(ev){var r=sc.getBoundingClientRect(),mx=(ev.clientX-r.left)*(1818/r.width),best=null,bd=24;
  for(var i=0;i<HUD_PEAKS.length;i++){var d=Math.abs(HUD_PEAKS[i].x-mx);if(d<bd){bd=d;best=HUD_PEAKS[i];}}
  var nk=best?best.c.skey:null;
  if(nk!==HUD_HOVER){HUD_HOVER=nk;var rows=document.querySelectorAll("#cb .row");
   for(var j=0;j<rows.length;j++){var rk=rows[j].getAttribute("data-k");rows[j].classList.toggle("hi",!!(nk&&rk===nk));}}};
 sc.onmouseleave=function(){HUD_HOVER=null;var rows=document.querySelectorAll("#cb .row.hi");for(var j=0;j<rows.length;j++)rows[j].classList.remove("hi");};
 sc.onclick=function(){if(HUD_HOVER)openDrawer(HUD_HOVER);};
 var cb=$("cb");if(cb){cb.onmouseover=function(ev){var t=ev.target;while(t&&t!==cb&&!t.getAttribute("data-k"))t=t.parentNode;
  if(t&&t.getAttribute("data-k"))HUD_HOVER=t.getAttribute("data-k");};
  cb.onmouseleave=function(){HUD_HOVER=null;};}})();
function chirp(n,f,dur){if(!SND)return;try{var AC=window.AudioContext||window.webkitAudioContext;
 var ac=chirp.ac||(chirp.ac=new AC());
 for(var i=0;i<n;i++){var o=ac.createOscillator(),g=ac.createGain();o.type="square";o.frequency.value=f||880;
  g.gain.value=0.05;o.connect(g);g.connect(ac.destination);var t=ac.currentTime+i*((dur||0.12)+0.07);
  o.start(t);o.stop(t+(dur||0.12));}}catch(e){}}
var RTONE={EVIL_TWIN:[3,1180],CELL_RECONFIG:[2,620],NEW_BSSID:[1,840],WATCHLIST_SEEN:[4,1480],OPEN_CIPHER:[1,520],UNSEEN_PCI_TAC:[2,700],NEW_CELL:[2,700]};
function sfx(kind){if(!SND)return;try{var AC=window.AudioContext||window.webkitAudioContext;
 var ac=chirp.ac||(chirp.ac=new AC());if(ac.state==="suspended")ac.resume();
 var t=ac.currentTime,o=ac.createOscillator(),g=ac.createGain();
 if(kind==="detent"){o.type="triangle";o.frequency.setValueAtTime(1420,t);o.frequency.exponentialRampToValueAtTime(320,t+0.022);
  g.gain.setValueAtTime(0.045,t);g.gain.exponentialRampToValueAtTime(0.001,t+0.024);o.connect(g);g.connect(ac.destination);o.start(t);o.stop(t+0.026);}
 else if(kind==="tab"){o.type="sine";o.frequency.setValueAtTime(920,t);o.frequency.exponentialRampToValueAtTime(1240,t+0.032);
  g.gain.setValueAtTime(0.035,t);g.gain.exponentialRampToValueAtTime(0.001,t+0.036);o.connect(g);g.connect(ac.destination);o.start(t);o.stop(t+0.038);}
 else if(kind==="lock"){o.type="triangle";o.frequency.setValueAtTime(680,t);o.frequency.setValueAtTime(1020,t+0.045);
  g.gain.setValueAtTime(0.04,t);g.gain.exponentialRampToValueAtTime(0.001,t+0.11);o.connect(g);g.connect(ac.destination);o.start(t);o.stop(t+0.12);}
 else if(kind==="alert"){o.type="sawtooth";o.frequency.setValueAtTime(520,t);o.frequency.setValueAtTime(780,t+0.06);
  g.gain.setValueAtTime(0.035,t);g.gain.exponentialRampToValueAtTime(0.001,t+0.16);o.connect(g);g.connect(ac.destination);o.start(t);o.stop(t+0.17);}
 }catch(e){}}
function alertSound(alerts){var nowS=NOW/1000;
 for(var i=0;i<alerts.length;i++){var a=alerts[i],ats=Date.parse(a.ts)/1000;
  if(isNaN(ats)||nowS-ats>150)continue;var k=a.ts+"|"+a.rule;if(ALKNOWN[k])continue;ALKNOWN[k]=1;
  if(window._opPulse)window._opPulse(1.0);
  var rt=RTONE[a.rule];if(rt)chirp(rt[0],rt[1],0.13);else if(a.sev==="HIGH")chirp(3,1180,0.13);else sfx("alert");}}
function openDrawer(skey){if(!skey)return;DRAWK=skey;
 fetch("/api/contact?key="+encodeURIComponent(skey)).then(function(r){return r.json()}).then(function(d){
  DW=d;var f=d.facts||{};var rows=[["KEY",d.key]];
  if(f.ssid!==undefined)rows.push(["SSID",f.ssid||"<hidden>"]);
  if(f.bssid)rows.push(["BSSID",f.bssid]);
  if(f.mhz)rows.push(["FREQ",f.mhz+" MHz  ch"+(f.chan||"?")]);
  if(f.rssi!==undefined&&f.rssi!==null)rows.push(["RSSI",f.rssi+" dBm"]);
  if(f.cipher&&f.cipher!=="?")rows.push(["CIPHER",f.cipher]);
  if(f.cell_id!==undefined&&f.cell_id!==null)rows.push(["CELL ID",f.cell_id]);
  if(f.tac!==undefined&&f.tac!==null)rows.push(["TAC",f.tac]);
  if(f.mcc!==undefined&&f.mcc!==null)rows.push(["PLMN",f.mcc+"/"+f.mnc]);
  if(f.first)rows.push(["FIRST SEEN",ago(f.first)+" ago"]);
  if(f.last)rows.push(["LAST SEEN",ago(f.last)+" ago"]);
  rows.push(["ACTIVE DAYS 7d",(d.active_days_7d||0)+" / 7"]);
  var ik=(INS&&INS.contacts)?INS.contacts[d.key]:null;
  if(ik){rows.push(["TREND 1h",ik.slope+" dB/h"+(ik.slope>=0.4?" (approaching)":ik.slope<=-0.4?" (receding)":" (steady)")]);
   rows.push(["DWELL 24h",ik.dwell_h+" h active"]);
   rows.push(["CLOSEST",ik.close+" dBm ("+ago(Date.now()/1000-ik.close_ago)+" ago)"]);}
  var h="";for(var i=0;i<rows.length;i++)h+='<div class="k">'+esc(rows[i][0])+'</div><div class="v">'+esc(rows[i][1])+'</div>';
  $("dwT").textContent=String(f.ssid||f.bssid||d.key).toUpperCase();
  $("dwB").innerHTML='<div class="kv">'+h+'</div>';
  $("dwN").value=d.note||"";
  $("dwS").textContent=d.watch?"UNWATCH":"WATCH *";DW.watch=d.watch;
  $("drawer").style.display="block";drawDW();}).catch(function(){});}
function drawDW(){var c=$("dwC");if(!c||!DW)return;var x=c.getContext("2d");var pts=DW.hist||[];
 x.fillStyle="#000";x.fillRect(0,0,860,160);
 x.strokeStyle="#0a3a3c";x.strokeRect(0.5,0.5,859,159);
 if(pts.length<2){x.fillStyle="#5fa8a6";x.font="14px 'JetBrains Mono'";x.fillText("NO HISTORY YET - COLLECTING",20,80);return;}
 var mn=-110,mx=-30,i,p0=null;x.strokeStyle="#FF4F00";x.beginPath();
 for(i=0;i<pts.length;i++){var px=20+(820*i/(pts.length-1));
  var v=Math.max(mn,Math.min(mx,pts[i][1]));var py=148-(120*(v-mn)/(mx-mn));
  p0?x.lineTo(px,py):x.moveTo(px,py);}
 x.stroke();
 x.fillStyle="#5fa8a6";x.font="12px 'JetBrains Mono'";
 x.fillText("-110 dBm",8,152);x.fillText("-30 dBm",8,16);
 var lp=pts[pts.length-1];x.fillStyle="#00FFCC";x.fillText(lp[1]+" dBm "+ago(lp[0])+" ago",660,16);}
function closeDrawer(){$("drawer").style.display="none";DRAWK=null;}
$("dwX").onclick=closeDrawer;
$("dwS").onclick=function(){if(!DW)return;
 fetch("/api/action",{method:"POST",headers:{"Content-Type":"application/json"},
  body:JSON.stringify({action:DW.watch?"watch_del":"watch_add",key:DW.key})})
  .then(function(){fm();});};
$("dwNB").onclick=function(){if(!DW)return;
 fetch("/api/action",{method:"POST",headers:{"Content-Type":"application/json"},
  body:JSON.stringify({action:"note_set",key:DW.key,txt:$("dwN").value})}).then(function(){toast("note saved");});};
var PCMD=[["GO HUB","hud"],["GO WI-FI","wifi"],["GO LTE","lte"],["GO ALERTS","alr"],["GO FORENSICS","fx"],["GO FIELD","field"],["GO PRESENCE","pres"],["GO GRAPH","graph"],["GO ACTIONS","act"],["SCENE PATROL","sp"],["SCENE HUNT","sh"],["SCENE SLEEP","ss"],["SHIFT REPORT","rep"],["TIME -60m","tm60"],["TIME -6h","tm360"],["GO LIVE","live"],["SOUND ON/OFF","snd"],["NIGHT MODE","night"]];
function palList(q){var cons=normContacts(),out=[],i;
 q=(q||"").toLowerCase();
 for(i=0;i<cons.length&&out.length<10;i++){var c=cons[i];
  var s=(c.id+" "+(c.id2||"")+" "+c.freq).toLowerCase();
  if(!q||s.indexOf(q)!==-1)
   out.push('<div class="pr" data-k="'+(c.skey||"")+'"><b>'+esc(c.id)+'</b> <span class="dim">'+esc(c.id2||"")+'</span> <span class="dim">'+esc(c.freq)+'</span></div>');}
 var nc=out.length;
 for(i=0;i<PCMD.length;i++){if(!q||PCMD[i][0].toLowerCase().indexOf(q)!==-1)
   out.push('<div class="pr" data-c="'+PCMD[i][1]+'"><b>'+PCMD[i][0]+'</b></div>');}
 $("palL").innerHTML=out.join("")||"";}
$("palL").onclick=function(ev){var t=ev.target;
 while(t&&t!==$("palL")&&!t.getAttribute("data-k")&&!t.getAttribute("data-c"))t=t.parentNode;
 if(t&&t.getAttribute("data-k")){$("pal").style.display="none";openDrawer(t.getAttribute("data-k"));}
 else if(t&&t.getAttribute("data-c")){$("pal").style.display="none";runCmd(t.getAttribute("data-c"));}};
$("findBtn").onclick=function(){$("pal").style.display="block";$("palI").value="";palList("");};
$("palX").onclick=function(){$("pal").style.display="none";};
$("palI").onkeyup=function(ev){palList(this.value);
 if(ev.key==="Enter"){var f=$("palL").querySelector(".pr");if(f)f.click();}};
$("sndBtn").onclick=function(){SND=!SND;this.textContent=SND?"SND":"MUTE";this.className="tb"+(SND?" on":"");if(SND)sfx("detent");};
$("eyeBtn").onclick=function(){EYE=!EYE;this.textContent=EYE?"EYE ON":"EYE";this.className="tb"+(EYE?" on":"");sfx("detent");};
$("nightBtn").onclick=function(){NIGHT=!NIGHT;document.body.className=NIGHT?"night":"";this.className="tb"+(NIGHT?" on":"");sfx("detent");};
function eyeTick(){if(!EYE||DRAWK)return;var cons=normContacts(),best=null,bd=0,i;
 for(i=0;i<cons.length;i++){var c=cons[i];if(!c.skey)continue;var pts=HISTS[c.skey]||[];
  if(pts.length<4)continue;var lo=1e9,hi=-1e9;
  for(var j=0;j<pts.length;j++){if(pts[j][1]<lo)lo=pts[j][1];if(pts[j][1]>hi)hi=pts[j][1];}
  if(hi-lo>bd){bd=hi-lo;best=c;}}
 if(best&&bd>=8)openDrawer(best.skey);}
setInterval(eyeTick,20000);
function drawFx2(){if(!M)return;var rows=(M.wifi||[]).slice();rows.sort(function(a,b){return a.mhz-b.mhz});
 var c=$("wf");if(!c)return;var x=c.getContext("2d");var W=1660,H=300;
 x.fillStyle="#000";x.fillRect(0,0,W,H);
 var rh=rows.length?Math.min(9,H/rows.length):9;
 for(var i=0;i<rows.length&&i*rh<H;i++){var r=rows[i];var pts=HISTS["w:"+r.bssid]||[];
  var buck={},k;for(k=0;k<pts.length;k++){var age=(NOW/1000-pts[k][0])/60;
   if(age>=0&&age<60)buck[Math.floor(age)]=pts[k][1];}
  buck[0]=r.rssi;
  for(var mn2=0;mn2<60;mn2++){var v=buck[mn2];if(v===undefined)continue;
   x.fillStyle=v>-55?"#00d8b0":v>-70?"#0a8a8e":v>-85?"#28605e":"#16403e";
   x.fillRect(W-1-mn2*(W/60),i*rh,Math.ceil(W/60)-1,Math.max(2,rh-1));}}
 x.fillStyle="#5fa8a6";x.font="12px 'JetBrains Mono'";
 x.fillText("NOW",W-46,12);x.fillText("-60 MIN",4,12);
 var c2=$("heat");if(!c2)return;var x2=c2.getContext("2d");
 x2.fillStyle="#000";x2.fillRect(0,0,1660,160);
 var days={},m3=1,k2;for(k2 in HISTS){var hp=HISTS[k2];
  for(var q=0;q<hp.length;q++){var dt=new Date(hp[q][0]*1000);
   var dd=Math.round((NOW/1000-hp[q][0])/86400);if(dd>6||dd<0)continue;
   var bk=dd+"_"+dt.getHours();days[bk]=(days[bk]||0)+1;if(days[bk]>m3)m3=days[bk];}}
 var cw=1660/24,chh=160/7;
 for(var dd2=0;dd2<7;dd2++)for(var hr=0;hr<24;hr++){var cnt=days[dd2+"_"+hr]||0;
  if(!cnt)continue;
  x2.fillStyle="rgba(0,216,176,"+(0.15+0.85*cnt/m3).toFixed(2)+")";
  x2.fillRect(hr*cw+2,dd2*chh+2,cw-4,chh-4);}
 x2.fillStyle="#5fa8a6";x2.font="12px 'JetBrains Mono'";
 x2.fillText("TODAY",4,14);x2.fillText("-6 DAYS",4,152);}
function occStrip(){var el=$("occ");if(!el)return;
 var tot=(OCC["2.4G"]||0)+(OCC["SUB5"]||0)+(OCC["5G"]||0)||1;
 function bar(nm,v){var pct=Math.min(100,Math.round(100*v/tot));
  return '<div class="ob"><span class="k">'+nm+'</span><span class="obar"><i style="width:'+pct+'%"></i></span><span>'+v+'</span></div>';}
 el.innerHTML=bar("2.4G",OCC["2.4G"]||0)+bar("SUB-5",OCC["SUB5"]||0)+bar("5G",OCC["5G"]||0)+
  '<div class="ob"><span class="k">PRESENCE 1H</span><span class="obn">'+(PRES||0)+'</span></div>';}
var cbEl=$("cb");
cbEl.onclick=function(ev){var t=ev.target;
 while(t&&t!==cbEl&&!t.getAttribute("data-k"))t=t.parentNode;
 if(t&&t.getAttribute("data-k"))openDrawer(t.getAttribute("data-k"));};
function tickClock(){var d=new Date(),c=$("clock"),dt=$("date");
 if(c)c.textContent=("0"+d.getHours()).slice(-2)+":"+("0"+d.getMinutes()).slice(-2)+":"+("0"+d.getSeconds()).slice(-2);
 if(dt)dt.textContent=d.toDateString().toUpperCase();}
tickClock();setInterval(tickClock,1000);
if(loadCache()){render();if(INS)narr();}
renderActs();connect();
if(!HUD_RAF)HUD_RAF=requestAnimationFrame(hudScopeLoop);
/* WS drives live state; avoid redundant /api/stage2 HTTP polling */
/* ===== SPECTRUM FIELD ===== */
var F=null,FIMG=null,FL={wifi:1,lte:1,evt:1,watch:1},FRAF=0,FNEXT=0;
var F0=2400,F1=6000,FW=1864,FH=1010;
var FSEG=[[2400,2485,0,0.38],[2485,5150,0.38,0.55],[5150,5900,0.55,1.0]];
function fX(m){for(var i=0;i<3;i++){var g=FSEG[i];
 if(m>=g[0]&&m<=g[1])return (g[2]+(m-g[0])/(g[1]-g[0])*(g[3]-g[2]))*FW;}
 return m<2400?0:FW;}
function fInv(x){var fx=x/FW;for(var i=0;i<3;i++){var g=FSEG[i];
 if(fx>=g[2]&&fx<=g[3])return g[0]+(fx-g[2])/(g[3]-g[2])*(g[1]-g[0]);}
 return 0;}
function fY(mi){return (F.mins-1-mi+0.5)/F.mins*FH;}
function fColor(v,a){var t=(v+100)/70;if(t<0)t=0;if(t>1)t=1;
 var r=45+181*t,g=204-177*t,b=211-90*t;
 return "rgba("+r.toFixed(0)+","+g.toFixed(0)+","+b.toFixed(0)+","+a.toFixed(2)+")";}
function lastMi(row){for(var mi=row.length-1;mi>=0;mi--)if(row.charCodeAt(mi)!==46)return mi;return 0;}
function buildField(){if(!F)return;var oc=document.createElement("canvas");oc.width=FW;oc.height=FH;
 var x=oc.getContext("2d");x.fillStyle="#05070f";x.fillRect(0,0,FW,FH);
 var i,gx;
 var FT=[2412,2437,2462,2620,5180,5500,5785,5885];
 for(i=0;i<FT.length;i++){gx=fX(FT[i]);x.strokeStyle="#232838";x.globalAlpha=.6;
  x.beginPath();x.moveTo(gx,20);x.lineTo(gx,FH);x.stroke();x.globalAlpha=1;
  x.fillStyle="#b6bcc9";x.font="bold 12px monospace";
  var lb=FT[i]<3000?(FT[i]+""):((FT[i]/1000).toFixed(2)+"G");
  x.fillText(lb,gx+3,15);}
 var mm,gy;
 for(mm=0;mm<=F.mins;mm+=120){gy=(F.mins-mm)/F.mins*FH;if(gy<8)gy=8;
  if(mm>0){x.strokeStyle="#1a1f2c";x.beginPath();x.moveTo(0,gy);x.lineTo(FW,gy);x.stroke();}
  x.fillStyle="#b6bcc9";x.font="bold 13px monospace";x.fillText(mm===0?"NOW":"-"+(mm/60)+"H",FW-58,gy+16);}
 if(FL.evt)for(i=0;i<F.evts.length;i++){var e=F.evts[i],ami=(F.t1-e.t)/60;
  if(ami>F.mins)continue;var ex=fX(e.mhz),eyy=fY(F.mins-1-ami);
  x.fillStyle="rgba(226,27,121,0.9)";x.fillRect(ex-3,eyy-3,6,6);
  x.strokeStyle="rgba(226,27,121,0.4)";x.lineWidth=1;
  x.beginPath();x.arc(ex,eyy,9,0,6.29);x.stroke();}
 var kk,idx=[];
 for(kk=0;kk<F.keys.length;kk++){var ke0=F.keys[kk];var cnt=0,r0=ke0.row;
  for(var z=0;z<r0.length;z++)if(r0.charCodeAt(z)!==46)cnt++;
  idx.push([cnt,kk]);}
 idx.sort(function(a,b){return b[0]-a[0];});
 var LABMAX={};for(var q2=0;q2<12&&q2<idx.length;q2++)LABMAX[F.keys[idx[q2][1]].k]=1;
 for(var k=0;k<F.keys.length;k++){var ke=F.keys[k];
  if(ke.kind==="wifi"&&!FL.wifi)continue;if(ke.kind==="lte"&&!FL.lte)continue;
  var w=Math.max(7,fX(ke.mhz+11)-fX(ke.mhz-11)),row=ke.row,mi,cc,v,a,yy,pxm=fX(ke.mhz)-w/2;
  for(mi=0;mi<row.length;mi++){cc=row.charCodeAt(mi);if(cc===46)continue;
   v=cc-140;a=0.20+0.8*Math.max(0,Math.min(1,(v+100)/70));
   x.fillStyle=fColor(v,a);
   yy=fY(mi);
   x.fillRect(pxm,yy-(ke.kind==="lte"?1.6:0.55),w,ke.kind==="lte"?2.2:1.35);
   if(mi+1<row.length&&row.charCodeAt(mi+1)===46){
    x.fillStyle=fColor(v,a*0.35);x.fillRect(pxm,yy+0.7,w,1.1);}}
  var lm=lastMi(row);
  if(LABMAX[ke.k]||F.watch.indexOf(ke.k)>=0){
   x.fillStyle=fColor(-40,0.95);x.font="bold 13px monospace";
   x.fillText(String(ke.label).slice(0,18),fX(ke.mhz)+w/2+4,Math.max(12,fY(lm)-3));}}
 FIMG=oc;}
function fieldLoop(){if(VIEW!=="field"||!FIMG){FRAF=0;return;}
 var c=$("field");if(!c){FRAF=0;return;}var x=c.getContext("2d");
 x.clearRect(0,0,FW,FH);x.drawImage(FIMG,0,0);
 if(TM.on){var ty=fY(Math.max(0,Math.min(F.mins,F.mins-(F.t1-TM.t)/60)));
  if(ty>=0&&ty<=FH){x.fillStyle="rgba(45,204,211,0.9)";x.fillRect(0,ty,FW,2);
   x.fillStyle="rgba(3,6,17,0.72)";x.fillRect(0,ty+2,FW,FH-ty);}}
 var nowT=Date.now()/1000,i;
 if(FL.evt)for(i=0;i<F.evts.length;i++){var e=F.evts[i],age=F.t1-e.t;
  if(age>1200||age<0)continue;
  var ph=((nowT-e.t)%4)/4,r=5+24*ph,al=(1-ph)*0.8;
  var ey=fY(F.mins-1-age/60);
  x.strokeStyle="rgba(226,27,121,"+al.toFixed(2)+")";x.lineWidth=2;
  x.beginPath();x.arc(fX(e.mhz),ey,r*1.6,0,6.29);x.stroke();}
 if(FL.watch&&F.watch)for(i=0;i<F.watch.length;i++){var wk=F.watch[i],found=null;
  for(var q=0;q<F.keys.length;q++)if(F.keys[q].k===wk){found=F.keys[q];break;}
  if(!found)continue;
  var pr=7+3*Math.sin(nowT*2.2);
  x.strokeStyle="rgba(45,204,211,"+(0.5+0.3*Math.sin(nowT*2.2)).toFixed(2)+")";x.lineWidth=2;
  x.beginPath();x.arc(fX(found.mhz),Math.min(FH-10,fY(lastMi(found.row))),pr,0,6.29);x.stroke();}
 var sa=0.40+0.20*Math.sin(nowT*2);
 x.fillStyle="rgba(45,204,211,"+sa.toFixed(2)+")";x.fillRect(0,0,FW,2);
 FRAF=requestAnimationFrame(fieldLoop);}
function startFieldLoop(){if(!FRAF)FRAF=requestAnimationFrame(fieldLoop);}
function loadField(){if(F&&Date.now()-FNEXT<60000){startFieldLoop();return;}
 FNEXT=Date.now();
 fetch("/api/field").then(function(r){return r.json()}).then(function(d){
  if(!d.keys){if($("fstat"))$("fstat").textContent="FIELD ERR: "+(d.error||"?");return;}
  F=d;buildField();
  if($("fstat"))$("fstat").textContent="FIELD: "+F.keys.length+" EMITTERS - "+F.evts.length+" EVENTS - 24H DEEP";
  startFieldLoop();
 }).catch(function(){if($("fstat"))$("fstat").textContent="FIELD: RELAY RETRY";FNEXT=0;});}
(function(){var bs=document.querySelectorAll("#fbar .tb");
 for(var i=0;i<bs.length;i++)(function(el){el.onclick=function(){var k=el.getAttribute("data-l");
  FL[k]=FL[k]?0:1;el.className="tb"+(FL[k]?" on":"");
  if(k==="wifi"||k==="lte")buildField();};})(bs[i]);})();
$("field").onclick=function(ev){if(!F)return;
 var r=this.getBoundingClientRect();
 var px=(ev.clientX-r.left)*(FW/r.width),py=(ev.clientY-r.top)*(FH/r.height);
 var mhz=fInv(px),mi=F.mins-1-Math.floor(py/FH*F.mins),best=null,bd=1e9;
 for(var i=0;i<F.keys.length;i++){var ke=F.keys[i];
  if(ke.kind==="wifi"&&!FL.wifi)continue;if(ke.kind==="lte"&&!FL.lte)continue;
  var d=Math.abs(Math.log(ke.mhz)-Math.log(mhz));if(d>0.02)continue;
  var hit=0;for(var dm=0;dm<=5;dm++){var qq=mi+dm;
   if(qq>=0&&qq<F.mins&&ke.row.charCodeAt(qq)!==46){hit=1;break;}}
  if(!hit)continue;if(d<bd){bd=d;best=ke;}}
 if(best)openDrawer(best.k);
 else toast("NO EMITTER @ "+mhz.toFixed(0)+" MHZ / "+(F.mins-1-mi)+" MIN AGO");};
/* WTF OS 1.0 Next-Gen Choreographed Ignition + Sweep-Triggered Spring Physics + Spatial Morph (zero gradients) */
var BOOT_RAF=0;
(function(){
 var bz=$("bootz"),bi=$("booti"),bm=$("bootMsg"),eb=$("enterB"),cv=$("bootCanvas"),clk=$("bootClk"),armed=false,exiting=false,bootLoaded=false;
 var EMIT=[],BINS=120,HIST_R=[],binVal=[],binVel=[],binPeak=[],binArmed=[],morphStart=0,morphing=false;
 for(var bi0=0;bi0<BINS;bi0++){binVal.push(0);binVel.push(0);binPeak.push(0);binArmed.push(0);}
 for(var hi=0;hi<16;hi++){var r0=[];for(var bi2=0;bi2<BINS;bi2++)r0.push(0);HIST_R.push(r0);}
 function relayTick(freq){if(!SND)return;try{var AC=window.AudioContext||window.webkitAudioContext;var ac=chirp.ac||(chirp.ac=new AC());
  if(ac.state==="suspended")return;var o=ac.createOscillator(),g=ac.createGain();o.type="triangle";o.frequency.value=freq||1850;
  g.gain.value=0.025;o.connect(g);g.connect(ac.destination);var nt=ac.currentTime;o.start(nt);o.stop(nt+0.007);}catch(e){}}
 function stopAnim(){if(BOOT_RAF){cancelAnimationFrame(BOOT_RAF);BOOT_RAF=0;}}
 function done(){if(exiting)return;exiting=true;setView("hud");morphing=true;morphStart=Date.now();relayTick(2400);
  if(bz)bz.className="morph";
  setTimeout(function(){stopAnim();if(bz&&bz.parentNode)bz.parentNode.removeChild(bz);},440);}
 function leave(){done();}
 eb.onclick=leave;
 document.addEventListener("keydown",function(ev){
  if((ev.key==="Enter"||ev.keyCode===13)&&bz&&bz.parentNode)done();});
 if(bi)bi.className="scan";
 function bar(p,msg){if(bi){bi.className="";bi.style.width=p+"%";}if(msg&&bm)bm.textContent=msg;}
 function arm(){armed=true;eb.className="go";}
 function mapBin(mhz){if(mhz<2380)return Math.max(2,Math.min(28,Math.round((mhz-700)/1950*26)+2));
  if(mhz<=2500)return Math.max(32,Math.min(68,Math.round((mhz-2400)/85*36)+32));
  return Math.max(72,Math.min(BINS-4,Math.round((mhz-5150)/750*(BINS-76))+72));}
 function easeOut4(u){u=Math.max(0,Math.min(1,u));return 1-Math.pow(1-u,4);}
 function easeOut3(u){u=Math.max(0,Math.min(1,u));return 1-Math.pow(1-u,3);}
 if(cv&&cv.getContext){
  var x=cv.getContext("2d"),W=1920,H=1200,t0=Date.now(),frame=0;
  function tick(){
   frame++;var nowMs=Date.now(),t=(nowMs-t0)*0.001;
   var mU=morphing?Math.min(1,(nowMs-morphStart)/420):0,mE=easeOut3(mU);
   if(clk&&(frame%12===1)){var d=new Date();clk.textContent=("0"+d.getHours()).slice(-2)+":"+("0"+d.getMinutes()).slice(-2)+":"+("0"+d.getSeconds()).slice(-2)+" LOCAL";}
   // Sweep beam progress: initial high-velocity acquisition sweep (0.42s -> 1.48s), then steady patrol sweep
   var initSweep=t<0.42?0:(t<1.48?easeOut3((t-0.42)/1.06):1);
   var su=t<1.48?initSweep:((t-1.48)*0.085)%1;
   var sBin=Math.round(su*(BINS-1));
   if(t>=0.42){var upTo=t<1.48?sBin:(BINS-1);for(var ab=0;ab<=upTo;ab++)binArmed[ab]=1;}
   // Compute target RF energy per bin (organic thermal noise + Gaussian skirts) and integrate spring physics
   var target=[],bsSeed=Math.floor(t*12);
   for(var k=0;k<BINS;k++){var nh=Math.sin(k*12.9898+bsSeed*78.233)*43758.5453;target.push(binArmed[k]?(1.4+(nh-Math.floor(nh))*1.9):0);}
   for(var ei=0;ei<EMIT.length;ei++){var em=EMIT[ei];
    for(var dk=-5;dk<=5;dk++){var idx=em.bin+dk;if(idx>=0&&idx<BINS&&binArmed[idx]){target[idx]=Math.max(target[idx],em.amp*Math.exp(-(dk*dk)/5.2));}}}
   var dt=0.0167,stiff=210,damp=17;
   for(var sb=0;sb<BINS;sb++){
    var acc=(target[sb]-binVal[sb])*stiff-binVel[sb]*damp;
    binVel[sb]+=acc*dt;binVal[sb]=Math.max(0,binVal[sb]+binVel[sb]*dt);
    if(binVal[sb]>binPeak[sb])binPeak[sb]=binVal[sb];
    else binPeak[sb]=Math.max(binVal[sb],binPeak[sb]-0.10);
   }
   if(frame%4===0){HIST_R.unshift(binVal.slice());if(HIST_R.length>8)HIST_R.pop();}
   // Background: solid pure black until tail of spatial morph (fades out cleanly over HUD)
   x.clearRect(0,0,W,H);
   var bgAlpha=morphing?Math.max(0,1-Math.max(0,(mU-0.38)/0.62)):1;
   if(bgAlpha>0.01){x.fillStyle="rgba(0,0,0,"+bgAlpha.toFixed(3)+")";x.fillRect(0,790,W,H-790);}
   var pL=64,pR=W-64,pW=pR-pL,pTop=496,pBot=1086;
   // Beat 1 (0.00s - 0.30s): Center horizontal ignition beam snapping outward
   if(t<0.75&&!morphing){
    var bU=easeOut4(t/0.28),bAl=t<0.32?1:Math.max(0,1-(t-0.32)/0.43);
    var halfW=(pW*0.5)*bU;
    x.strokeStyle="rgba(45,204,211,"+bAl.toFixed(2)+")";x.lineWidth=1.5;x.beginPath();
    x.moveTo(W*0.5-halfW,pTop+0.5);x.lineTo(W*0.5+halfW,pTop+0.5);x.stroke();
    if(t<0.36){x.fillStyle="rgba(255,255,255,"+bAl.toFixed(2)+")";x.fillRect(W*0.5-halfW-2,pTop-1,4,3);x.fillRect(W*0.5+halfW-2,pTop-1,4,3);}
   }
   // Beat 2 (0.18s - 0.64s): Precision band-locked vertical rails only (zero unaligned background noise)
   var bd1=pL+(30/(BINS-1))*pW,bd2=pL+(70/(BINS-1))*pW;
   var frameP=easeOut3((t-0.22)/0.34);
   if(frameP>0.01&&!morphing){
    // Plot instrument bounding frame + band dividers (zero decorative ruler ornament)
    x.strokeStyle="rgba(30,39,58,"+frameP.toFixed(2)+")";x.strokeRect(pL+0.5,pTop+0.5,pW,pBot-pTop);
    x.strokeStyle="rgba(148,163,192,"+(0.28*frameP).toFixed(2)+")";x.beginPath();
    x.moveTo(bd1+0.5,pTop);x.lineTo(bd1+0.5,pTop+(pBot-pTop)*frameP);
    x.moveTo(bd2+0.5,pTop);x.lineTo(bd2+0.5,pTop+(pBot-pTop)*frameP);x.stroke();
    x.font="700 10px 'JetBrains Mono',monospace";x.fillStyle="rgba(178,189,210,"+frameP.toFixed(2)+")";
    x.fillText("SPAN: 3-BAND PIECEWISE (LTE / 2.4G / 5G)  ·  REF -10 dBm (25 dB/DIV)  ·  TRACE: LIVE + PEAK HOLD",pL+12,pTop+16);
   }
   // 2.5D Perspective RF Terrain Horizon — restrained height so ENTER DECK dominates focal hierarchy
   var baseFar=584-(584-398)*mE,baseNear=1054-(1054-398)*mE,peakH=420+(236-420)*mE;
   var depthMult=1-mE;
   // Exact linear 25 dB/div calibrated axis (-10 to -110 dBm = 100 dB span) with crisp horizontal gridlines
   if(frameP>0.05&&!morphing){
    x.font="700 10px 'JetBrains Mono',monospace";
    var dbM=[["-10",baseNear-peakH],["-35",baseNear-peakH*0.75],["-60",baseNear-peakH*0.50],["-85",baseNear-peakH*0.25],["-110",baseNear]];
    for(var di2=0;di2<dbM.length;di2++){
     var dy2=dbM[di2][1];
     x.strokeStyle="rgba(255,255,255,"+(0.11*frameP).toFixed(3)+")";x.beginPath();x.moveTo(pL,dy2+0.5);x.lineTo(pR,dy2+0.5);x.stroke();
     x.strokeStyle="rgba(168,180,202,"+(0.55*frameP).toFixed(2)+")";x.beginPath();x.moveTo(pL-6,dy2+0.5);x.lineTo(pL,dy2+0.5);x.stroke();
     x.fillStyle="rgba(178,189,210,"+frameP.toFixed(2)+")";x.fillText(dbM[di2][0]+" dBm",10,dy2+3);}
   }
   if(t>=0.36){
    var hudL=84,hudR=1902,pInB=112;
    if(!morphing){x.save();x.beginPath();x.rect(pL+1,pTop+22,pW-2,pBot-pTop-42);x.clip();
     // Perspective vanishing rails locking the 2.5D RF terrain geometry
     x.strokeStyle="rgba(45,204,211,0.14)";x.lineWidth=1;x.beginPath();
     x.moveTo(pL,baseNear);x.lineTo(pL+pInB,baseFar);
     x.moveTo(pR,baseNear);x.lineTo(pR-pInB,baseFar);
     x.moveTo(bd1,baseNear);x.lineTo(pL+pInB+(30/(BINS-1))*(pW-pInB*2),baseFar);
     x.moveTo(bd2,baseNear);x.lineTo(pL+pInB+(70/(BINS-1))*(pW-pInB*2),baseFar);
     x.stroke();}
    for(var ri=HIST_R.length-1;ri>=0;ri--){
     if(morphing&&ri>0&&mU>0.55)continue;
     var depth=(ri/(HIST_R.length-1))*depthMult,yBase=baseNear-depth*(baseNear-baseFar);
     var mL=pL+(hudL-pL)*mE+depth*pInB,mR=pR+(hudR-pR)*mE-depth*pInB,span=mR-mL;
     var row=HIST_R[ri],scaleH=(1-depth*0.52)*peakH;
     if(!morphing){
      x.beginPath();
      for(var bi3=0;bi3<BINS;bi3++){
       var px=mL+(bi3/(BINS-1))*span,py=yBase-row[bi3]*scaleH/100;
       if(bi3===0)x.moveTo(px,py);else x.lineTo(px,py);
      }
      x.lineTo(mL+span,pBot);x.lineTo(mL,pBot);x.closePath();
      x.fillStyle="#000000";x.fill();
     }
     x.beginPath();
     for(var bi4=0;bi4<BINS;bi4++){
      var px2=mL+(bi4/(BINS-1))*span,py2=yBase-row[bi4]*scaleH/100;
      if(bi4===0)x.moveTo(px2,py2);else x.lineTo(px2,py2);
     }
     var bTier=[0.90,0.34,0.26,0.20,0.16,0.12,0.09,0.07];
     var al=(ri===0)?(0.90*(1-mU*0.45)):(bTier[Math.min(ri,bTier.length-1)]*(1-mE));
     x.strokeStyle="rgba(45,204,211,"+al.toFixed(2)+")";
     x.lineWidth=(ri===0)?2:1;x.stroke();
    }
    // Crisp white 1px peak-hold caps on front trace
    if(!morphing){
     x.fillStyle="rgba(255,255,255,0.88)";
     for(var pkB=0;pkB<BINS;pkB++){
      if(binPeak[pkB]>14){
       var pkX=pL+(pkB/(BINS-1))*pW,pkY=baseNear-(binPeak[pkB]*peakH/100);
       x.fillRect(pkX-2,pkY-2,4,2);
      }
     }
    }
    if(!morphing)x.restore();
   }
   // Front-ridge real emitter callout stems (unified baseline, deduped labels, snapped to live peak)
   if(EMIT.length&&!morphing){
    var placed=[],usedLbl={};
    for(var mi=0;mi<EMIT.length&&placed.length<5;mi++){
     var e2=EMIT[mi];
     if(!e2.lbl||!binArmed[e2.bin]||binVal[e2.bin]<10)continue;
     var ex=pL+(e2.bin/(BINS-1))*pW,ey=baseNear-(binVal[e2.bin]*peakH/100);
     var ov=false;for(var pj=0;pj<placed.length;pj++)if(Math.abs(placed[pj]-ex)<220){ov=true;break;}
     if(ov)continue;placed.push(ex);
     var lbl2=usedLbl[e2.lbl]?(e2.lbl+(e2.bin>=70?" 5G":" 2G")):e2.lbl;usedLbl[e2.lbl]=1;
     var tw2=136,flip2=(ex+12+tw2>pR-28);
     var tx2=flip2?(ex-tw2-12):(ex+12);
     tx2=Math.max(pL+16,Math.min(pR-tw2-28,tx2));
     var ty2=pTop+48;
     x.strokeStyle="rgba(45,204,211,0.82)";x.lineWidth=1;x.beginPath();x.moveTo(ex+0.5,ey-4);x.lineTo(ex+0.5,ty2+14);x.lineTo(flip2?(tx2+tw2):tx2,ty2+14);x.stroke();
     x.fillStyle="#ffffff";x.fillRect(ex-2,ey-2,4,4);
     x.fillStyle="#0a101d";x.fillRect(tx2,ty2,tw2,28);
     x.strokeStyle="#25324a";x.strokeRect(tx2+0.5,ty2+0.5,tw2-1,27);
     x.font="700 10px 'JetBrains Mono',monospace";x.fillStyle="#f0f4fa";
     x.fillText(lbl2,tx2+7,ty2+12);
     x.fillStyle="#2dccd3";x.fillText(e2.sig+" dBm",tx2+7,ty2+24);
    }
   }
   // Horizon frequency axis labels + labeled acquisition/patrol sweep cursor
   if(frameP>0.2&&!morphing){
    x.font="700 11px 'JetBrains Mono',monospace";x.fillStyle="rgba(180,191,212,"+frameP.toFixed(2)+")";
    x.fillText("BAND A · LTE 700-2600 MHz",pL+12,pBot-10);
    x.fillText("BAND B · ISM 2.40-2.48 GHz",bd1+12,pBot-10);
    x.fillText("BAND C · U-NII 5.15-5.88 GHz",bd2+12,pBot-10);
    if(t>=0.42){
     var sx=pL+su*pW;
     var sMhz=sBin<30?(700+sBin/30*1900):sBin<70?(2400+(sBin-30)/40*85):(5150+(sBin-70)/50*735);
     var fastMode=(t<1.48);
     x.strokeStyle=fastMode?"rgba(255,255,255,0.68)":"rgba(45,204,211,0.34)";x.lineWidth=fastMode?1.5:1;
     x.beginPath();x.moveTo(sx+0.5,pTop+44);x.lineTo(sx+0.5,pBot-24);x.stroke();
     var mTxt=(sMhz>=3000?(sMhz/1000).toFixed(2)+" GHz":Math.round(sMhz)+" MHz");
     var mxB=Math.max(pL+12,Math.min(pR-96,sx-42));
     x.fillStyle="#0b1120";x.fillRect(mxB,pTop+24,84,16);x.strokeStyle=fastMode?"#ffffff":"#2dccd3";x.strokeRect(mxB+0.5,pTop+24.5,83,15);
     x.fillStyle="#ffffff";x.font="700 9px 'JetBrains Mono',monospace";x.fillText(mTxt,mxB+12,pTop+35);
    }
   }
   BOOT_RAF=requestAnimationFrame(tick);
  }
  BOOT_RAF=requestAnimationFrame(tick);
 }
 window.bootFeed=function(d){if(exiting||!bz||!bz.parentNode)return;if(d&&(d.state||d.wifi))loadBootData(d);};
 function countUp(el,target,suffix){
  var st0=Date.now(),dur=220;
  function step(){var u=Math.min(1,(Date.now()-st0)/dur);
   el.innerHTML='<i></i>'+Math.round(target*easeOut3(u))+suffix;
   if(u<1)requestAnimationFrame(step);}
  step();}
 function loadBootData(d){
  var s=d.state||{},keys=["wifi","lte","ble","gnss","rtl_sdr","sdcard"],
      live=0,tot=keys.length,i;
  var raw=[],wf=d.wifi||[];
  for(i=0;i<wf.length;i++)if(wf[i].rssi!=null&&wf[i].rssi>-110){
   var sn=(wf[i].ssid&&wf[i].ssid!=="?"&&wf[i].ssid!=="<hidden>")?wf[i].ssid:"";
   raw.push({bin:mapBin(wf[i].mhz||2437),amp:Math.max(4,Math.min(100,wf[i].rssi+110)),sig:wf[i].rssi,lbl:sn?sn.slice(0,14):""});}
  var lc=s.lte_cells||[];
  for(i=0;i<lc.length;i++){raw.push({bin:mapBin(1950),amp:68,sig:lc[i].rsrp||-82,lbl:"LTE PCI "+(lc[i].pci!=null?lc[i].pci:"?")});}
  raw.sort(function(a,b){return b.sig-a.sig;});
  EMIT=raw;
  if(bootLoaded)return;
  bootLoaded=true;
  var bmEl=$("bootMods"),bays=bmEl?bmEl.querySelectorAll(".bb-bay"):[];
  var states=[];
  for(i=0;i<keys.length;i++){
   var v=(s[keys[i]]||"").toUpperCase(),ok=v.indexOf("LIVE")>=0||v.indexOf("OK")>=0;
   if(keys[i]==="sdcard"&&d.ring&&d.ring.length)ok=true;
   if(ok)live++;
   states.push({ok:ok,num:(keys[i]==="wifi"&&s.wifi_networks!=null)?s.wifi_networks:(keys[i]==="sdcard"&&d.ring&&d.ring.length?d.ring.length:null),
    suf:(keys[i]==="wifi"?" BSS":(keys[i]==="sdcard"?" RING":"")),txt:ok?"LIVE":"STANDBY"});
  }
  // Snappy 55ms hardware bus cascade synchronized with status readout
  bar(22,"CALIBRATING 6 HARDWARE BUSES");
  for(var idx=0;idx<bays.length&&idx<states.length;idx++){
   (function(biIdx,stObj,bayEl){
    setTimeout(function(){
     if(exiting)return;
     bayEl.className="bb-bay flash "+(stObj.ok?"ok":"sb");
     relayTick(1500+biIdx*140);
     var stEl=bayEl.querySelector(".bb-st");
     if(stEl){
      if(stObj.num!=null)countUp(stEl,stObj.num,stObj.suf);
      else stEl.innerHTML=(stObj.ok?'<i></i>':'')+stObj.txt;
     }
     setTimeout(function(){bayEl.className="bb-bay "+(stObj.ok?"ok":"sb");},65);
     if(biIdx===states.length-1)bar(Math.max(35,Math.round(live/tot*100)),live+"/"+tot+" SUBSYSTEMS LIVE · "+(s.wifi_networks||wf.length)+" CARRIERS LOCKED");
    },40+biIdx*55);
   })(idx,states[idx],bays[idx]);
  }
  arm();
 }
 if(M)loadBootData(M);
 setTimeout(function(){if(bootLoaded||exiting)return;
  fetch("/api/stage2").then(function(r){return r.json()}).then(function(d){if(!bootLoaded)loadBootData(d);}).catch(function(){});
 },250);
 setTimeout(function(){if(!armed)bar(100,"TELEMETRY ARMED · READY");arm();},8000);
 if(navigator.userAgent.indexOf(" wv")>=0){setTimeout(done,3600);}
})();


// ================= W3 PRESENCE =================
var PRES=null;
function loadPres(){if(!INS){fetchINS();}
 var now=Date.now()/1000,cs=INS?INS.contacts:{},keys=Object.keys(cs),i,j;
 var here=[],rows=[];
 for(i=0;i<keys.length;i++){var k=keys[i],d=cs[k];
  if(d.last_ago<=120)here.push([k,d]);}
 here.sort(function(a,b){return a[1].close-b[1].close;});
 var hh="";for(i=0;i<here.length&&i<20;i++){
  hh+='<span class="chip hot" data-k="'+here[i][0]+'">'+esc(here[i][1].label)+' '+here[i][1].close+' dBm</span>';}
 $("presNow").innerHTML=hh||'<div class="quiet">NOBODY IN RANGE RIGHT NOW</div>';
 keys.sort(function(a,b){return cs[a].last_ago-cs[b].last_ago;});
 var rh="";
 for(i=0;i<keys.length&&i<36;i++){var k2=keys[i],d2=cs[k2],pts=HISTS[k2]||[];
  var bk={};for(j=0;j<pts.length;j++){var h=Math.floor(pts[j][0]/3600);bk[h]=(bk[h]||0)+1;}
  var cells="";for(j=0;j<24;j++){var hb=Math.floor(now/3600)-(23-j),n=bk[hb]||0;
   cells+='<i style="background:rgba(45,204,211,'+Math.min(0.85,0.10+n*0.12).toFixed(2)+')"></i>';}
  var tr=trMark(k2);
  rh+='<div class="prow" data-k="'+k2+'"><div class="pl">'+esc(d2.label)+'</div>'+
   '<div class="ph">'+cells+'</div><div class="pt">'+(d2.last_ago<90?"HERE":d2.last_ago+"s")+' '+tr+'</div>'+
   '<div class="pw">'+d2.dwell_h+'h · '+d2.slope+' dB/h</div></div>';}
 $("presGrid").innerHTML=rh;
 $("presCount").textContent=here.length+" here now · 24h rhythm →";
 $("presGrid").onclick=function(ev){var t=ev.target;
  while(t&&t!==$("presGrid")&&!t.getAttribute("data-k"))t=t.parentNode;
  if(t&&t.getAttribute("data-k"))openDrawer(t.getAttribute("data-k"));};
 $("presNow").onclick=function(ev){var t=ev.target;
  while(t&&t!==$("presNow")&&!t.getAttribute("data-k"))t=t.parentNode;
  if(t&&t.getAttribute("data-k"))openDrawer(t.getAttribute("data-k"));};}

// ================= W4 RELATIONSHIP GRAPH =================
var GN=null;
function loadGraph(){var ks=Object.keys(HISTS||{}),i,j;
 var buck={},top=[],bmin=9e15,bmax=0;
 for(i=0;i<ks.length;i++){var pts=HISTS[ks[i]],bt={};
  for(j=0;j<pts.length;j++){var b=Math.floor(pts[j][0]/300);bt[b]=1;
   if(pts[j][0]<bmin)bmin=pts[j][0];if(pts[j][0]>bmax)bmax=pts[j][0];}
  buck[ks[i]]=bt;top.push([pts.length,ks[i]]);}
 var NB=Math.max(1,Math.floor(bmax/300)-Math.floor(bmin/300)+1);
 var bcnt={};for(i=0;i<ks.length;i++){var c0=0;for(var k9 in buck[ks[i]])c0++;bcnt[ks[i]]=c0;}
 top.sort(function(a,b){return b[0]-a[0];});
 var sel=[],pick={};
 for(i=0;i<top.length&&sel.length<24;i++){if(top[i][0]<6)break;
  if(bcnt[top[i][1]]<0.5*NB){sel.push(top[i][1]);pick[top[i][1]]=1;}}
 for(i=0;i<top.length&&sel.length<30;i++)if(!pick[top[i][1]]&&top[i][0]>=15)sel.push(top[i][1]);
 var nodes=sel.map(function(kk2){return {k:kk2,x:0,y:0,vx:0,vy:0,deg:0};});
 var ssidOf={},cn=normContacts();
 for(i=0;i<cn.length;i++)if(cn[i].skey&&cn[i].id2)ssidOf[cn[i].skey]=String(cn[i].id2).trim();
 var edges=[],best={};
 for(i=0;i<nodes.length;i++)for(j=i+1;j<nodes.length;j++){
  var a1=buck[nodes[i].k],b1=buck[nodes[j].k],w=0,kk;
  for(kk in a1)if(b1[kk])w++;
  var ca=bcnt[nodes[i].k],cb=bcnt[nodes[j].k],lift=(ca&&cb)?(w*NB/(ca*cb)):0;
  var sameSS=ssidOf[nodes[i].k]&&ssidOf[nodes[i].k]===ssidOf[nodes[j].k];
  if(sameSS||w>=6&&lift>=1.4){edges.push([i,j,sameSS?Math.max(w,10):w]);nodes[i].deg++;nodes[j].deg++;}
  else if(w>=2&&bcnt[nodes[i].k]<0.5*NB){
   var bi=best[i]||{l:-1};if(lift>bi.l)best[i]={j:j,w:w,l:lift};}}
 for(i=0;i<nodes.length;i++){var bb2=best[i];
  if(bb2&&bb2.w>=2&&nodes[i].deg===0){edges.push([i,bb2.j,bb2.w]);nodes[i].deg++;nodes[bb2.j].deg++;}}
  var mv=[],av=[];
 for(var q9=0;q9<nodes.length;q9++){if(pick[nodes[q9].k])mv.push(q9);else av.push(q9);}
 for(var i2=0;i2<nodes.length;i2++){
  if(pick[nodes[i2].k]){var mi2=mv.indexOf(i2);var ang=(mi2/Math.max(1,mv.length))*6.283+0.13;
   nodes[i2].x=932+Math.cos(ang)*330;nodes[i2].y=470+Math.sin(ang)*170;}
  else{var ai2=av.indexOf(i2);var ang2=(ai2/Math.max(1,av.length))*6.283;
   nodes[i2].x=932+Math.cos(ang2)*700;nodes[i2].y=470+Math.sin(ang2)*330;}}
 GN={nodes:nodes,edges:edges,buck:buck,bcnt:bcnt,NB:NB};drawGraph();}
function drawGraph(){if(!GN)return;var c=$("graphC"),x=c.getContext("2d"),i;
 x.fillStyle="#030611";x.fillRect(0,0,1864,940);
 for(i=0;i<GN.edges.length;i++){var e=GN.edges[i],A=GN.nodes[e[0]],B=GN.nodes[e[1]];
  x.strokeStyle="rgba(45,204,211,"+Math.min(0.55,0.10+e[2]*0.04).toFixed(2)+")";x.lineWidth=1+e[2]*0.1;
  x.beginPath();x.moveTo(A.x,A.y);x.lineTo(B.x,B.y);x.stroke();}
 x.lineWidth=1;
 for(i=0;i<GN.nodes.length;i++){var n=GN.nodes[i],r=6+Math.min(8,n.deg),hot=WATCH&&WATCH[n.k];
  x.fillStyle=hot?"#e21b79":(n.k.indexOf("w:")===0?"#2dccd3":"#b6bcc9");
  x.beginPath();x.arc(n.x,n.y,r,0,6.29);x.fill();
  if(hot){x.strokeStyle="#e21b79";x.beginPath();x.arc(n.x,n.y,r+5,0,6.29);x.stroke();}}
 var i3;
 for(i3=0;i3<GN.nodes.length;i3++){var n2=GN.nodes[i3];
  var big=(n2.deg>=1||(WATCH&&WATCH[n2.k]));
  var lb=(INS&&INS.contacts[n2.k])?INS.contacts[n2.k].label:n2.k.slice(2,14);
  lb=String(lb).slice(0,big?18:10);
  var tx=n2.x+12;if(tx+lb.length*8>1850)tx=n2.x-12-lb.length*8;
  x.font=big?"bold 14px monospace":"11px monospace";
  x.fillStyle=big?"#f2f2f2":"#8a90a0";x.fillText(lb,tx,n2.y+4);}}
// ================= W5 SCENES =================
var SCENE=localStorage.getItem("deck_scene")||"patrol";
function applyScene(sc){SCENE=sc;localStorage.setItem("deck_scene",sc);
 var lb=$("sceneLbl");if(lb)lb.textContent=" // "+sc.toUpperCase();
 if(sc==="patrol"){setView("hud");if(!SND)$("sndBtn").click();document.body.className=NIGHT?"night":"";}
 if(sc==="hunt"){setView("graph");if(!SND)$("sndBtn").click();}
 if(sc==="sleep"){setView("hud");if(SND)$("sndBtn").click();document.body.className="sleep"+(NIGHT?" night":"");}}
var sr=$("sceneRow");if(sr)sr.onclick=function(ev){var t=ev.target;
 while(t&&t!==sr&&!t.getAttribute("data-s"))t=t.parentNode;
 if(t){var m={"data-s":"patrol"};applyScene(t.getAttribute("data-s"));}};
function runCmd(c){if(c==="sp")applyScene("patrol");else if(c==="sh")applyScene("hunt");
 else if(c==="ss")applyScene("sleep");else if(c==="rep")openReport();
 else if(c==="tm60")tmSet(60);else if(c==="tm360")tmSet(360);
 else if(c==="live")tmLive();else if(c==="snd")$("sndBtn").click();
 else if(c==="night")$("nightBtn").click();
 else setView(c);}

// ================= W6 SHIFT REPORT =================
function openReport(){var now=Date.now()/1000,cs=(INS&&INS.contacts)||{},i;
 var L=[],arr=(INS&&INS.arrivals)||[],ap=(INS&&INS.approaching)||[],rc=(INS&&INS.receding)||[];
 var silent=0;for(var k in cs)if(cs[k].last_ago>900&&cs[k].last_ago<5400)silent++;
 L.push("SHIFT REPORT — "+new Date().toString());
 L.push("window: last 60 min · source: live rf.db (zero synthetic)");
 L.push("");
 L.push("AIRSPACE: "+(M&&M.state?Object.keys(M.state).length:0)+" subsystems · presence_1h "+PRES+" · occupancy "+JSON.stringify(OCC));
 L.push("CONTACTS tracked: "+Object.keys(cs).length+" · here now: "+(function(){var n=0;for(var k2 in cs)if(cs[k2].last_ago<=120)n++;return n;})());
 L.push("");
 L.push("ARRIVALS (first seen <15m): "+(arr.length?arr.map(function(k){return cs[k].label;}).join(", "):"none"));
 L.push("APPROACHING: "+(ap.length?ap.slice(0,6).map(function(k){return cs[k].label+" +"+cs[k].slope;}).join(" · "):"none"));
 L.push("RECEDING: "+(rc.length?rc.slice(0,6).map(function(k){return cs[k].label+" "+cs[k].slope;}).join(" · "):"none"));
 L.push("WENT SILENT (15-90m): "+silent);
 L.push("");
 var al=(M&&M.watchdog&&M.watchdog.alerts)||[],by={};
 for(i=0;i<al.length;i++){var r=al[i].rule||"?";by[r]=(by[r]||0)+1;}
 L.push("ALERTS: "+al.length+" total");
 for(var r2 in by)L.push("  "+r2+": "+by[r2]);
 if(F&&F.evts){var fe={};for(i=0;i<F.evts.length;i++){var r3=F.evts[i].rule;fe[r3]=(fe[r3]||0)+1;}
  L.push("FIELD events 24h: "+F.evts.length);
  for(var r4 in fe)L.push("  "+r4+": "+fe[r4]);}
 L.push("");
 L.push("WATCHED: "+((M&&M.watch)||[]).join(", ")||"none");
 $("repB").textContent=L.join("\n");$("rep").style.display="block";}
$("repX").onclick=function(){$("rep").style.display="none";};
$("repCopy").onclick=function(){var t=document.createRange();t.selectNodeContents($("repB"));
 var sel=window.getSelection();sel.removeAllRanges();sel.addRange(t);
 try{document.execCommand("copy");toast("report copied");}catch(e){toast("select + copy manually");}};
/* Always land on HUD from splash; scenes only switch on explicit operator action */
// ================= NG12-NG15: OPERATOR RIG, GROK STUDIO & TACTILE AUDIO =================
(function(){
 var OP_STATE={active:null,items:[],grok_ready:false,img:null,imgReady:false,alertPulse:0,lastBlink:0,blinkT:0,frame:0};
 window._opPulse=function(v){OP_STATE.alertPulse=Math.max(OP_STATE.alertPulse,v||1.0);};

 function applyOperator(op){
  if(!op)return;
  OP_STATE.active=op;
  var nm=(op.name||"RECON01").toUpperCase();
  var bn=$("bootOpName");if(bn)bn.textContent=nm+" · "+(op.video?"LIVE FEED":"NEURAL RIG");
  var bt=$("bootOpTag");if(bt)bt.textContent="OP // "+nm;
  var bs=$("bootOpStat");if(bs)bs.textContent=op.video?"OPTICAL SYNC · 24FPS":"STATIC LOCK";
  var ot=$("opTitle");if(ot)ot.textContent="OP · "+nm;
  var os=$("opSrc");if(os)os.textContent=(op.source==="grok"?"GROK SYNTH":"LOCAL RIG")+" · 2D CANVAS";
  var bv=$("bootVid"),bi=$("bootOpImg");
  if(bv&&bi){
   if(op.video){
    bi.style.display="none";bv.style.display="block";
    if(bv.getAttribute("src")!==op.video){bv.setAttribute("src",op.video);try{bv.load();bv.play();}catch(e){}}
   }else{
    try{bv.pause();}catch(e){}
    bv.style.display="none";bi.style.display="block";
    if(op.portrait)bi.src=op.portrait+"?t="+Date.now();
   }
  }
  if(op.portrait){
   var im=new Image();
   im.onload=function(){OP_STATE.img=im;OP_STATE.imgReady=true;};
   im.src=op.portrait+"?t="+Date.now();
  }
 }

 function renderRoster(){
  var box=$("opRoster");if(!box)return;
  var items=OP_STATE.items||[],act=OP_STATE.active||{};
  if(!items.length){box.innerHTML='<div class="dim" style="font-size:11px">NO SAVED OPERATORS</div>';return;}
  var h="";
  for(var i=0;i<items.length;i++){
   var it=items[i],on=(act.portrait&&it.portrait===act.portrait);
   h+='<div class="op-card'+(on?' on':'')+'" data-idx="'+i+'">'
    +'<img src="'+esc(it.portrait)+'" alt="'+esc(it.name)+'"/>'
    +'<div class="op-cn">'+esc(it.name)+'</div></div>';
  }
  box.innerHTML=h;
  var cards=box.querySelectorAll(".op-card");
  for(var j=0;j<cards.length;j++){
   cards[j].onclick=function(){
    var idx=parseInt(this.getAttribute("data-idx"),10);
    var it=OP_STATE.items[idx];if(!it)return;
    sfx("detent");
    selectOperator(it);
   };
  }
 }

 function selectOperator(it){
  fetch("/api/operator/select",{method:"POST",headers:{"Content-Type":"application/json"},
   body:JSON.stringify({name:it.name,portrait:it.portrait,video:it.video||"",source:it.video?"local":"grok"})})
  .then(function(r){return r.json();})
  .then(function(d){if(d&&d.ok&&d.active){applyOperator(d.active);renderRoster();toast("operator "+d.active.name);}})
  .catch(function(){});
 }

 function loadOperators(){
  fetch("/api/operator/list").then(function(r){return r.json();}).then(function(d){
   if(!d)return;
   OP_STATE.items=d.items||[];
   OP_STATE.grok_ready=!!d.grok_ready;
   if(d.active)applyOperator(d.active);
   renderRoster();
   var gs=$("opGenStat");
   if(gs)gs.textContent=OP_STATE.grok_ready?"GROK KEY ARMED · AUTO-KEYS TO #000000":"ENTER XAI_API_KEY TO ARM GROK";
  }).catch(function(){});
 }
 loadOperators();

 // Pause splash video on ENTER DECK to free Chrome 56 hardware decoder
 var eb=$("enterB");
 if(eb){eb.addEventListener("click",function(){sfx("lock");var bv=$("bootVid");if(bv){try{bv.pause();}catch(e){}}});}

 // Wire tactile audio detents on nav tabs & top buttons
 var tabs=document.querySelectorAll("#tabs .tab");
 for(var ti=0;ti<tabs.length;ti++){tabs[ti].addEventListener("click",function(){sfx("tab");});}
 var fb=$("findBtn");if(fb)fb.addEventListener("click",function(){sfx("detent");});

 // Operator Studio Drawer (ng14)
 function openOpDrawer(){sfx("detent");var d=$("opDrawer");if(d)d.style.display="block";loadOperators();}
 function closeOpDrawer(){sfx("detent");var d=$("opDrawer");if(d)d.style.display="none";}
 var ob=$("opBtn");if(ob)ob.onclick=openOpDrawer;
 var og=$("opGenBtn");if(og)og.onclick=openOpDrawer;
 var ox=$("opDrwX");if(ox)ox.onclick=closeOpDrawer;
 var oc=$("opCycleBtn");
 if(oc)oc.onclick=function(){
  sfx("detent");
  if(!OP_STATE.items||OP_STATE.items.length<2){toast("generate more operators with GROK");return;}
  var cur=OP_STATE.active&&OP_STATE.active.portrait,idx=0;
  for(var i=0;i<OP_STATE.items.length;i++){if(OP_STATE.items[i].portrait===cur){idx=(i+1)%OP_STATE.items.length;break;}}
  selectOperator(OP_STATE.items[idx]);
 };
 var chips=document.querySelectorAll("#opPresets .op-chip");
 for(var ci=0;ci<chips.length;ci++){
  chips[ci].onclick=function(){sfx("detent");var pr=$("opPrompt");if(pr)pr.value=this.getAttribute("data-p")||"";};
 }
 var go=$("opGoBtn");
 if(go)go.onclick=function(){
  var pr=$("opPrompt"),nm=$("opName"),ky=$("opKey"),st=$("opGenStat");
  var prompt=(pr&&pr.value||"").trim();
  if(!prompt){if(st)st.textContent="PROMPT REQUIRED";return;}
  sfx("lock");
  go.textContent="SYNTHESIZING...";
  if(st)st.textContent="CALLING XAI GROK IMAGINE...";
  fetch("/api/operator/generate",{method:"POST",headers:{"Content-Type":"application/json"},
   body:JSON.stringify({prompt:prompt,name:(nm&&nm.value||"").trim(),api_key:(ky&&ky.value||"").trim(),save_key:true})})
  .then(function(r){return r.json();})
  .then(function(d){
   go.textContent="GENERATE WITH GROK";
   if(d&&d.ok&&d.active){
    if(st)st.textContent="SYNTH LOCKED · "+d.active.name;
    applyOperator(d.active);loadOperators();sfx("lock");toast("operator "+d.active.name+" live");
   }else{
    if(st)st.textContent=(d&&d.err)||"GENERATION FAILED";
    sfx("alert");
   }
  }).catch(function(e){
   go.textContent="GENERATE WITH GROK";
   if(st)st.textContent="NETWORK ERROR";
  });
 };

 // Reactive 2D Canvas Operator Rig (ng13 - zero gradients, Chrome 56 safe)
 function drawOpRig(){
  requestAnimationFrame(drawOpRig);
  if(VIEW!=="hud")return;
  var c=$("opCanvas");if(!c)return;
  var x=c.getContext("2d"),W=c.width,H=c.height;
  OP_STATE.frame++;
  var t=OP_STATE.frame/60;
  x.clearRect(0,0,W,H);

  // Compute live peak dBm & focus emitter from HUD_CONS
  var peakDbm=-110,focusLbl="WIDEBAND SCAN",liveN=0;
  if(typeof HUD_CONS!=="undefined"&&HUD_CONS.length){
   liveN=HUD_CONS.length;
   for(var i=0;i<HUD_CONS.length;i++){
    var cc=HUD_CONS[i];
    if(cc.sig!=null&&cc.sig>peakDbm)peakDbm=cc.sig;
    if(HUD_HOVER&&cc.skey===HUD_HOVER)focusLbl=String(cc.id||cc.skey).toUpperCase().slice(0,18);
   }
  }
  if(DRAWK&&DW&&DW.facts)focusLbl=String(DW.facts.ssid||DW.facts.bssid||DRAWK).toUpperCase().slice(0,18);
  var rfNorm=Math.max(0,Math.min(1,(peakDbm+105)/75));
  if(OP_STATE.alertPulse>0)OP_STATE.alertPulse=Math.max(0,OP_STATE.alertPulse-0.015);

  // Update operator bio every 15 frames
  if(OP_STATE.frame%15===0){
   var pk=$("opPeak");if(pk)pk.textContent=(peakDbm>-109?(peakDbm+" dBm"):"-- dBm");
   var fc=$("opFocus");if(fc)fc.textContent=focusLbl;
   var st=$("opState");
   if(st){
    if(OP_STATE.alertPulse>0.15){st.textContent="ANOMALY LOCK";st.style.color="#e21b79";}
    else if(HUD_HOVER||DRAWK){st.textContent="TARGET LOCK";st.style.color="#2dccd3";}
    else{st.textContent=liveN>0?("TRACKING "+liveN):"STANDBY";st.style.color="#2dccd3";}
   }
  }

  // Subtle tactical backplane grid (pure flat hairlines, zero gradients)
  x.strokeStyle="rgba(45,204,211,0.07)";x.lineWidth=1;x.beginPath();
  for(var gx=24;gx<W;gx+=28){x.moveTo(gx+0.5,0);x.lineTo(gx+0.5,H);}
  for(var gy=24;gy<H;gy+=28){x.moveTo(0,gy+0.5);x.lineTo(W,gy+0.5);}
  x.stroke();

  // Draw operator portrait with deterministic breathing bob & scale
  if(OP_STATE.imgReady&&OP_STATE.img){
   var breath=Math.sin(t*1.55);
   var dy=breath*2.2,sc=1.0+breath*0.006;
   var iw=OP_STATE.img.naturalWidth||760,ih=OP_STATE.img.naturalHeight||720;
   var fit=Math.max(W/iw,H/ih)*sc;
   var dw=iw*fit,dh=ih*fit;
   var dx=(W-dw)/2,dy0=(H-dh)/2+dy+4;
   x.drawImage(OP_STATE.img,dx,dy0,dw,dh);
  }else{
   x.fillStyle="#2dccd3";x.font="700 11px 'JetBrains Mono',monospace";
   x.fillText("LOADING OPERATOR...",64,H/2);
  }

  // Subtle optical scanline sweep
  var scanY=(t*38)%H;
  x.fillStyle=OP_STATE.alertPulse>0.15?"rgba(226,27,121,0.16)":"rgba(45,204,211,0.12)";
  x.fillRect(0,Math.floor(scanY),W,2);

  // Live RF energy equalizer bars on bottom-left corner of portrait stage
  var bars=10,bw=4,bg=3,bx0=10,by0=H-10;
  for(var bi=0;bi<bars;bi++){
   var bh=Math.round((4+rfNorm*18)*(0.55+0.45*Math.abs(Math.sin(t*4.2+bi*0.7))));
   x.fillStyle=(OP_STATE.alertPulse>0.2&&bi>=7)?"#e21b79":"#2dccd3";
   x.fillRect(bx0+bi*(bw+bg),by0-bh,bw,bh);
  }

  // Corner targeting brackets (magenta on anomaly pulse, cyan nominal)
  var bc=OP_STATE.alertPulse>0.15?"#e21b79":"rgba(45,204,211,0.72)";
  x.strokeStyle=bc;x.lineWidth=1.5;var m=8,L=12;
  x.beginPath();
  x.moveTo(m,m+L);x.lineTo(m,m);x.lineTo(m+L,m);
  x.moveTo(W-m-L,m);x.lineTo(W-m,m);x.lineTo(W-m,m+L);
  x.moveTo(m,H-m-L);x.lineTo(m,H-m);x.lineTo(m+L,H-m);
  x.moveTo(W-m-L,H-m);x.lineTo(W-m,H-m);x.lineTo(W-m,H-m-L);
  x.stroke();
 }
 requestAnimationFrame(drawOpRig);
})();

