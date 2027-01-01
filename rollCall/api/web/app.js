(function(){
"use strict";

const parts=window.location.pathname.split("/").filter(Boolean);
const URL_MODE=parts[1], URL_TOKEN=parts[2];
const IS_GROUP=URL_MODE==="group";
const API_GROUP="/api/v1/web/group/"+URL_TOKEN;
const LS_NAME="rollcall_name";
const LS_NAME_OVERRIDE="rollcall_name_override";
const LS_TG_USER_ID="rc_verified_tg_user_id";
const LS_TG_NAME="rc_verified_tg_name";
const LS_TG_USERNAME="rc_verified_tg_username";
const LS_ID_TOKEN="rc_identity_token";
const LS_AFTER_SIGNIN="rc_after_signin";   // what to do once signed in (_resumeAfterSignIn)
// This visitor's standing in the group, for people the bot can't see
// (_loadMembership). Declared up here: renderAcctMenu reads it early.
let _membership=null, _membershipFor=null;

// Verified Telegram identity from deep-link verification (persists across sessions)
let _verifiedUserId=parseInt(localStorage.getItem(LS_TG_USER_ID))||null;
let _verifiedName=localStorage.getItem(LS_TG_NAME)||null;
// For Mini App sessions TG_USER.username is already set from the SDK; for
// tg-verify sessions it comes back from the status endpoint and is stored.
let _verifiedUsername=localStorage.getItem(LS_TG_USERNAME)||null;
// Signed proof of identity (from tg-verify or Mini App auth). Presented to the
// server in place of a raw, forgeable user id on identity-sensitive calls.
let _idToken=localStorage.getItem(LS_ID_TOKEN)||null;

// Migration: users who verified before id_tokens existed have a remembered
// user id but no signed token, leaving them unable to attribute votes or use
// admin actions and with no visible way to re-verify. Drop the stale verified
// flag (keeping their name) so the "Verify with Telegram" CTA reappears. TG
// (Mini App) users mint a fresh token via _miniappAuth and are unaffected.
if(_verifiedUserId&&!_idToken){
  _verifiedUserId=null;
  localStorage.removeItem(LS_TG_USER_ID);
}

// Admin-issued weblogin redirect: ?weblogin_code=<code> lands here after the
// server peeks (not consumes) a single-use admin-issued token just to find
// which group to redirect to (GET /auth/weblogin/{token} in auth.py). The
// code itself — not the final id_token — is what's in this URL, since a
// plain browser navigation can't carry the X-Identity-Token header every
// other identity-bearing request now uses. Strip it from the URL immediately
// (so it isn't bookmarked/shared) and POST-redeem it for the real id_token,
// which arrives in a JSON response body, never a URL. Blocks the entry
// point below (via _weblogInRedeemPromise) so the rest of the page doesn't
// start loading with a stale/absent identity while this is in flight.
let _weblogInRedeemPromise=null;
(function(){
  try{
    const p=new URLSearchParams(window.location.search);
    const code=p.get("weblogin_code");
    if(code){
      p.delete("weblogin_code");
      const qs=p.toString();
      const clean=window.location.pathname+(qs?"?"+qs:"");
      history.replaceState(null,"",clean);
      _weblogInRedeemPromise=fetch("/api/v1/auth/weblogin/redeem",{
        method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({token:code}),
        signal:AbortSignal.timeout(10000),
      }).then(async r=>{
        if(!r.ok)throw new Error((await r.json().catch(()=>({}))).detail||"Login link redemption failed");
        const data=await r.json();
        localStorage.setItem(LS_ID_TOKEN,data.id_token);
        _idToken=data.id_token;
      }).catch(e=>{
        console.warn("weblogin redeem failed:",e.message);
      });
    }
  }catch(_){}
})();

// Email sign-in link: ?email_code=<code>, mailed by /auth/email/start (or
// /auth/email/link). Same shape as the weblogin code above, and it reuses
// that promise so every place already waiting for a redemption waits for
// this one too. The code is POSTed, so a mail scanner that opens the link
// can't spend it.
(function(){
  try{
    const p=new URLSearchParams(window.location.search);
    const code=p.get("email_code");
    if(!code)return;
    p.delete("email_code");
    const qs=p.toString();
    history.replaceState(null,"",window.location.pathname+(qs?"?"+qs:""));
    // A "confirm your email" link only works where it was asked for, signed
    // in with Telegram — so the stored sign-in goes along with the code.
    const hdrs={"Content-Type":"application/json"};
    if(_idToken)hdrs["X-Identity-Token"]=_idToken;
    _weblogInRedeemPromise=fetch("/api/v1/auth/email/verify",{
      method:"POST",headers:hdrs,
      body:JSON.stringify({code}),
      signal:AbortSignal.timeout(10000),
    }).then(async r=>{
      const data=await r.json().catch(()=>({}));
      if(!r.ok)throw new Error(data.detail||"That sign-in link didn't work");
      data.guest_name=localStorage.getItem(LS_NAME)||"";   // what they called themselves here before
      _verifiedUserId=data.user_id;_verifiedName=data.name;_idToken=data.id_token;
      localStorage.setItem(LS_ID_TOKEN,data.id_token);
      localStorage.setItem(LS_TG_USER_ID,String(data.user_id));
      localStorage.setItem(LS_TG_NAME,data.name);
      localStorage.setItem(LS_NAME,data.name);
      currentName=data.name;
      setTimeout(()=>_afterEmailSignIn(data),0);
    }).catch(e=>{
      setTimeout(()=>toast(e.message||"That sign-in link didn't work",5000),0);
    });
  }catch(_){}
})();

// Admin-issued guest voting link: ?guest=<name> pre-fills and saves a guest
// display name. This is a convenience deep link, NOT an identity grant —
// guest voting is already open to anyone who types any name on this page
// with no login of any kind, so this can't escalate access; it only saves
// a proxy/non-Telegram member the trouble of typing their own name. Never
// overwrites a name already set for this browser.
(function(){
  try{
    const p=new URLSearchParams(window.location.search);
    const g=p.get("guest");
    if(g&&!localStorage.getItem(LS_NAME)&&!localStorage.getItem(LS_NAME_OVERRIDE)){
      localStorage.setItem(LS_NAME,g.replace(/\s+/g," ").trim().slice(0,64));
      p.delete("guest");
      const qs=p.toString();
      const clean=window.location.pathname+(qs?"?"+qs:"");
      history.replaceState(null,"",clean);
    }
  }catch(_){}
})();

// Only show "invalid URL" when a token IS present but the mode is wrong (corrupted link).
// No token = home screen, handled at the bottom of the file.
if(URL_TOKEN&&(URL_MODE!=="join"&&URL_MODE!=="group")){
  $("loading").classList.add("hidden");
  showError("Invalid URL. Use the link shared in your group.");
}

// ── Telegram detection ─────────────────────────────────────────────────────
const tg=window.Telegram&&window.Telegram.WebApp;
let TG_USER=null;
if(tg&&tg.initDataUnsafe&&tg.initDataUnsafe.user){
  TG_USER=tg.initDataUnsafe.user;
  document.body.classList.add("tg-mode");
  tg.ready();tg.expand();
}
const TG_NAME=TG_USER?(TG_USER.first_name||(TG_USER.username?"@"+TG_USER.username:null))||null:null;

// ── Mini App session token (HMAC-verified identity) ────────────────────────
const MA_TOKEN_KEY="rc_ma_token";
let _maToken=sessionStorage.getItem(MA_TOKEN_KEY);

async function _miniappAuth(){
  if(!tg||!tg.initData)return;
  try{
    const r=await fetch("/api/v1/auth/telegram/miniapp",{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({init_data:tg.initData}),
      signal:AbortSignal.timeout(8000),
    });
    if(!r.ok)return;
    const d=await r.json();
    _maToken=d.token;
    sessionStorage.setItem(MA_TOKEN_KEY,_maToken);
    if(d.id_token){_idToken=d.id_token;localStorage.setItem(LS_ID_TOKEN,_idToken);}
    renderIdentity();
  }catch(_){}
}

// ── State ──────────────────────────────────────────────────────────────────
// TG users can override display name; stored under a separate LS key so it
// doesn't bleed into guest sessions on the same device.
let currentName;
if(TG_NAME){
  currentName=localStorage.getItem(LS_NAME_OVERRIDE)||TG_NAME;
}else{
  currentName=localStorage.getItem(LS_NAME)||_verifiedName||"";
}
let currentVote=null, activeRcData=null, groupData=null, activeTabIdx=0, voting=false;

// Sign-in dialog. The rows it shows are BORROWED from the identity card, in
// card order — moved, never cloned, because two copies of #name-input would
// make every getElementById a coin toss (the same reason #acct-wrap is moved
// between headers rather than duplicated). _signinHome records where each row
// came from, and doubles as the "dialog is open" flag; it's declared up here
// with the other page state because renderIdentity() reads it.
const SIGNIN_ROWS=["identity-picker-row","name-input-row","email-input-row","tg-deeplink-row","tg-widget-wrap"];
let _signinHome=null;   // [{el, parent, next}] — where each row came from

// ── DOM ────────────────────────────────────────────────────────────────────
function $(x){return document.getElementById(x)}

// Native confirm() is not universally available. Telegram's in-app webview
// (and some iOS webviews) neuter it: it returns undefined without ever
// showing a dialog, so `if(!await _confirmAction(...))return;` silently bails and the
// button looks dead. That is every destructive action in this app — sign
// out, end rollcall, delete template, merge identity — and it only became
// reachable inside Telegram once the Mini App header was restored.
//
// Prefer Telegram's own dialog when we're in the Mini App; fall back to
// confirm(); and if confirm() answers `undefined` (i.e. it never asked),
// treat that as "go ahead" — the user pressed the button, and no dialog
// was ever shown for them to cancel. A real Cancel returns false, which is
// distinguishable from undefined.
function _confirmAction(msg){
  return new Promise(resolve=>{
    const w=window.Telegram&&window.Telegram.WebApp;
    // The SDK script loads in a plain browser too, reporting version 6.0;
    // showConfirm needs 6.2 and logs a console error before throwing.
    if(w&&typeof w.showConfirm==="function"&&typeof w.isVersionAtLeast==="function"&&w.isVersionAtLeast("6.2")){
      try{w.showConfirm(msg,ok=>resolve(!!ok));return;}catch(_){/* fall through */}
    }
    let r;
    try{r=window.confirm(msg);}catch(_){r=undefined;}
    resolve(r===undefined?true:!!r);
  });
}

function esc(s){return String(s||"").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;")}
// Money (rollCall/money.py): every amount from the server is a whole number
// in the group's currency's smallest unit (₹ for INR, cents for USD). The
// group payload carries {code, symbol, decimals}; INR shows exactly as before.
let _cur={code:"INR",symbol:"₹",decimals:0};     // until the group's own arrives
function _setCurrency(c){if(c&&c.code)_cur={code:c.code,symbol:c.symbol,decimals:Number(c.decimals)||0};}
function _moneyNum(n){
  n=Math.trunc(Number(n)||0);const d=_cur.decimals;
  if(!d)return String(n);
  const sign=n<0?"-":"",a=Math.abs(n),f=10**d;
  if(a%f===0&&_cur.code==="INR")return `${sign}${a/f}`;      // ₹300, not ₹300.00
  return `${sign}${Math.floor(a/f)}.${String(a%f).padStart(d,"0")}`;
}
function _money(n){return _cur.symbol+_moneyNum(n);}
// A fee is free text: add the currency only to a bare number ("₹600" showed
// as "₹₹600").
function _feeText(fee){const t=String(fee).trim();return /^\d/.test(t)?_cur.symbol+t:t;}
// What someone typed → stored units, or NaN. "12.5" → 1250.
function _moneyIn(v){
  const t=String(v??"").trim().replace(/[,\s]/g,"").replace(/^[^0-9.+-]+/,"");
  if(!/^[+-]?\d+(\.\d+)?$/.test(t))return NaN;
  const[w,f=""]=t.replace(/^[+-]/,"").split(".");
  const frac=f.replace(/0+$/,"");
  if(frac.length>_cur.decimals)return NaN;
  const val=Number(w)*10**_cur.decimals+(_cur.decimals?Number(frac.padEnd(_cur.decimals,"0")):0);
  return t.startsWith("-")?-val:val;
}
function _upiOk(){return _cur.code==="INR";}
// Handler arguments are passed as data (data-args="${rcArgs(...)}", see
// shared/actions.js), never spliced into JS source — so there is no JS-string
// escaping layer any more, and esc() is the only escaping templates need.
// Relative-time label for a sqlite "YYYY-MM-DD HH:MM:SS" timestamp (as
// returned by db.get_proxy_name_activity) — used by the merge-identities
// review list's recency badge.
function _relTime(ts){
  if(!ts)return"";
  const d=new Date(String(ts).replace(" ","T")+"Z");
  if(isNaN(d))return"";
  const days=Math.floor((Date.now()-d.getTime())/86400000);
  if(days<1)return"today";
  if(days<2)return"1d ago";
  if(days<30)return`${days}d ago`;
  const months=Math.floor(days/30);
  if(months<12)return`${months}mo ago`;
  return`${Math.floor(months/12)}y ago`;
}

// ── Recent activity (services/activity.py) ───────────────────────────────
// What a Telegram group sees in its chat — who voted, what changed — for
// members on the web, most of all web-only groups. Collapsed; loads on open.
let _actOpen=false,_actItems=null,_actErr="";
function _syncActivityCard(){
  const c=document.getElementById("activity-card");
  if(!c)return;
  if(!IS_GROUP||!_idToken){c.classList.add("hidden");return;}
  c.classList.remove("hidden");
  _renderActivity();
}
function _actWhen(iso){
  const d=new Date(iso);if(isNaN(d))return"";
  const m=Math.floor((Date.now()-d.getTime())/60000);
  if(m<1)return"just now";if(m<60)return`${m}m ago`;
  const h=Math.floor(m/60);if(h<24)return`${h}h ago`;
  return `${Math.floor(h/24)}d ago`;
}
function _renderActivity(){
  const c=document.getElementById("activity-card");
  if(!c)return;
  let h=`<button type="button" class="act-toggle" data-on-click="toggleActivity" aria-expanded="${_actOpen}">`+
    `<span>📰 Recent activity</span><span class="act-chev">${_actOpen?"▾":"▸"}</span></button>`;
  if(_actOpen){
    if(_actErr)h+=`<p class="teams-sub">${esc(_actErr)}</p>`;
    else if(_actItems===null)h+=`<p class="teams-sub">Loading…</p>`;
    else if(!_actItems.length)h+=`<p class="teams-sub">Nothing in the last two weeks.</p>`;
    else h+=`<ul class="act-list">`+_actItems.map(i=>`<li class="act-item"><span class="act-text">${esc(i.text)}</span><span class="act-when">${esc(_actWhen(i.at))}</span></li>`).join("")+`</ul>`+
      `<p class="rt-note">Last two weeks.</p>`;
  }
  c.innerHTML=h;
}
window.toggleActivity=async function(){
  _actOpen=!_actOpen;
  _renderActivity();
  if(!_actOpen)return;
  _actErr="";_actItems=null;_renderActivity();
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/activity`,
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    const d=await res.json().catch(()=>({}));
    if(!res.ok){_actErr=d.detail||"Couldn't load activity.";}
    else _actItems=d.items||[];
  }catch(_){_actErr="Couldn't load activity.";}
  _renderActivity();
};

// ── Theme ─────────────────────────────────────────────────────────────────
// Theme (Light / Dark / Auto) lives in /shared/theme-init.js — one copy for
// every surface; the header buttons call its window.toggleTheme.

// ── Toast ──────────────────────────────────────────────────────────────────
window.toast=toast;            // shared/actions.js copyText() says "copied" with it
function toast(msg,ms=2800){
  const el=$("toast-local");el.textContent=msg;el.classList.add("show");
  clearTimeout(el._t);el._t=setTimeout(()=>el.classList.remove("show"),ms);
}

// ── Copy link ──────────────────────────────────────────────────────────────
window.copyPageLink=function(){
  if(!IS_GROUP){
    toast("⚠ This link expires when the rollcall ends. Ask an admin for the permanent group link.",4000);
  }
  const url=window.location.href;
  if(navigator.clipboard){navigator.clipboard.writeText(url).then(()=>toast("Link copied! Share it with your group.")).catch(()=>toast(url,5000));}
  else{toast(url,5000);}
};

// ── Identity ───────────────────────────────────────────────────────────────
function renderIdentity(){
  if(currentName){
    $("name-input-row").classList.add("hidden");
    $("identity-picker-row").classList.add("hidden");
    $("name-tag-row").classList.remove("hidden");
    const badge=$("id-badge");
    if(TG_NAME){
      const isOverride=currentName!==TG_NAME;
      badge.className="id-badge tg";
      const label=isOverride?"via Telegram ✎":_maToken?"✅ Verified":"via Telegram";
      badge.innerHTML=`✈ ${esc(currentName)} <span style="font-size:.72rem;font-weight:500;opacity:.75">${label}</span>`;
    }else{
      badge.className="id-badge guest";
      if(_verifiedUserId){
        badge.innerHTML=`✅ ${esc(currentName)} <span style="font-size:.72rem;font-weight:500;opacity:.75">${_isLocalUid(_verifiedUserId)?"Signed in with email":"Telegram verified"}</span>`;
      }else{
        badge.innerHTML=`👤 ${esc(currentName)}`;
      }
    }
    // One label, one destination. This button used to read "🔒 Locked" at 55%
    // opacity for verified users — a state, not an action, styled as if
    // disabled — and it was the only route to signing out. Now it opens the
    // same account menu the header chip does, so identity actions exist in
    // exactly one place regardless of where you reach them from.
    const changeBtn=$("name-change-btn");
    if(changeBtn){
      changeBtn.textContent="Manage ▾";
      changeBtn.style.opacity="";
      changeBtn.title="Change name, or sign out";
    }
    // Show "Verify with Telegram" only for non-TG, non-verified users in group mode
    const actions=document.querySelector(".id-inner .id-actions");
    if(actions){
      let vBtn=document.getElementById("verify-tg-btn");
      const needsVerify=IS_GROUP&&!TG_NAME&&!_verifiedUserId;
      if(needsVerify&&!vBtn){
        vBtn=document.createElement("button");
        vBtn.id="verify-tg-btn";
        vBtn.className="id-change";
        vBtn.style.color="var(--tg-theme-link-color,#2563eb)";
        vBtn.title="Link your Telegram identity to this browser";
        vBtn.textContent="🔗 Verify with Telegram";
        vBtn.onclick=()=>startTgVerify();
        actions.appendChild(vBtn);
      }else if(!needsVerify&&vBtn){
        vBtn.remove();
      }
    }
  }else{
    $("name-tag-row").classList.add("hidden");
    if(IS_GROUP&&!TG_NAME){
      // Group mode with no identity: one button, which opens the dialog.
      // The chooser itself is shown there, not here.
      if(!_signinHome)$("signin-prompt-row").classList.remove("hidden");
      $("identity-picker-row").classList.add("hidden");
      $("name-input-row").classList.add("hidden");
    }else{
      // Join link or Mini App without a name yet: go straight to name input.
      // This is "what should we call you", not a sign-in, so it stays inline.
      $("signin-prompt-row").classList.add("hidden");
      $("identity-picker-row").classList.add("hidden");
      $("name-input-row").classList.remove("hidden");
    }
  }
  if(currentName)$("signin-prompt-row").classList.add("hidden");
  // Login Widget: same rule as the "Verify with Telegram" deep-link option
  // above (needsVerify) — worth loading whenever verifying would still help.
  // Note this only ever HIDES the block; revealing it is _loadLoginWidget's
  // call, and it makes that call only once Telegram has rendered a real
  // button. Unhiding from here is what produced a labelled empty gap (or a
  // frame full of Telegram's own error text) on deployments where the widget
  // was never set up.
  const widgetWrap=$("tg-widget-wrap");
  if(widgetWrap){
    const showWidget=IS_GROUP&&!TG_NAME&&!_verifiedUserId;
    if(showWidget)_loadLoginWidget();
    else widgetWrap.classList.add("hidden");
  }
  // While the sign-in dialog has these rows on loan, a background re-render
  // must not leave it empty — but it must also not drag the user back to the
  // chooser after they've tapped Guest, so only the both-hidden case is
  // rescued. The inline prompt stays hidden meanwhile: the dialog IS the
  // prompt while it's open.
  if(_signinHome){
    $("signin-prompt-row").classList.add("hidden");
    const p=$("identity-picker-row"),n=$("name-input-row");
    if(p&&n&&p.classList.contains("hidden")&&n.classList.contains("hidden")){
      p.classList.remove("hidden");
    }
  }
  _syncIdentityCardVisibility();
  // Header chip mirrors whatever the identity card just decided, so the two
  // can never disagree about who you are.
  renderAcctControl();
}

// The identity card is a container for four rows that are each independently
// hidden — and while the sign-in dialog has them on loan it holds none of
// them. An empty card still paints its border and padding, so the page showed
// a blank rounded box above the vote buttons. Hide the card when there's
// nothing in it to show.
function _syncIdentityCardVisibility(){
  const card=$("identity-card");
  if(!card)return;
  // With no rollcall there is nothing to identify yourself FOR, so the strip
  // is just another line of text in a column whose whole job is to say
  // "nothing is on right now".
  if(IS_GROUP&&!activeRcData&&!_signinHome){card.classList.add("hidden");return;}
  const anyVisible=[...card.children].some(el=>!el.classList.contains("hidden"));
  card.classList.toggle("hidden",!anyVisible);
}

$("name-save-btn").addEventListener("click",saveName);
$("name-input").addEventListener("keydown",e=>{if(e.key==="Enter")saveName()});
// The identity strip's Manage button and the header chip open the same menu.
$("name-change-btn").addEventListener("click",e=>{
  e.stopPropagation();
  openAcctMenu();
});

// The actual change-name flow, now reached from that menu rather than from a
// button whose label described a state.
async function _doChangeName(){
  if(TG_NAME&&_idToken){
    // Inside Telegram Mini App: name is set by Telegram and cannot be changed
    // while the user is authenticated. There's no local override possible.
    toast("Your name is set by Telegram and cannot be changed here.",3500);
    return;
  }
  if(_verifiedUserId){
    const ok=await _confirmAction("Changing your name will unlink your Telegram verification.\nYou can re-verify after setting a new name.");
    if(!ok)return;
    _clearStoredIdentity();
  }
  currentName="";
  if(TG_NAME)localStorage.removeItem(LS_NAME_OVERRIDE);
  else localStorage.removeItem(LS_NAME);
  $("name-tag-row").classList.add("hidden");
  if(IS_GROUP&&!TG_NAME){
    $("name-input-row").classList.add("hidden");
    $("identity-picker-row").classList.remove("hidden");
  }else{
    $("name-input").value="";
    $("name-input-row").classList.remove("hidden");
    $("name-input").focus();
  }
}

function saveName(){
  // Collapsed like the server's clean_guest_text does, or "Ravi  K" is saved
  // as "Ravi K" and this page never recognises the vote as its own.
  const val=$("name-input").value.replace(/\s+/g," ").trim();if(!val){$("name-input").focus();return;}
  currentName=val.slice(0,64);
  if(TG_NAME)localStorage.setItem(LS_NAME_OVERRIDE,currentName);
  else localStorage.setItem(LS_NAME,currentName);
  _syncPushGuestName();
  // Naming yourself IS the guest sign-in, so the dialog's job is done.
  if(_signinHome){closeSignIn();return;}
  renderIdentity();detectCurrentVote();
  if(IS_GROUP)loadWebStats();
}

// ── Account control (header) ───────────────────────────────────────────────
// One always-visible place showing who you are, with an unambiguous Sign out.
// The previous sign-out was a "🔒 Locked" button at 55% opacity inside the
// identity card — labelled with a state rather than an action, styled as if
// disabled, and reachable only by guessing it was clickable.

// Drops every stored credential and identity hint. Shared by Sign out and by
// the identity card's Change-name path so the two can't drift apart.
function _clearStoredIdentity(){
  _verifiedUserId=null;_verifiedName=null;_verifiedUsername=null;_idToken=null;
  localStorage.removeItem(LS_TG_USER_ID);
  localStorage.removeItem(LS_TG_NAME);
  localStorage.removeItem(LS_TG_USERNAME);
  localStorage.removeItem(LS_ID_TOKEN);
  _stopVerifyPoll();
}

// The server no longer takes this sign-in: it ran out, or "sign out
// everywhere" ended it. Kept, the page went on saying who you are while your
// admin tools and dues quietly disappeared.
function _signInEnded(){
  const here=String(_idToken||"").split(".").length>3;   // a one-group login link: still good in its own group
  if(here){_idToken=null;_verifiedUserId=null;_verifiedName=null;currentName="";}
  else _signOutHere();
  _setAdminCheckFailed("signed-out");
  renderIdentity();
  toast(here?"That login link is for another group. Sign in to use this one.":"Your sign-in has ended. Please sign in again.",5000);
}

window.signOut=async function(){
  if(!await _confirmAction("Sign out of RollCall on this device?\n\nYour votes stay on the group — you'll just need to sign in again to vote or manage the group."))return;
  _signOutHere("Signed out");
};

// Sign-out without asking: shared by Sign out and by deleting the account.
function _signOutHere(msg){
  _clearStoredIdentity();
  _membership=null;_membershipFor=null;
  const mc=document.getElementById("membership-card");if(mc)mc.classList.add("hidden");
  currentName="";
  localStorage.removeItem(LS_NAME);
  localStorage.removeItem(LS_NAME_OVERRIDE);
  closeAcctMenu();
  // Admin state is derived from identity, so it has to go with it — otherwise
  // the admin card stays on screen for a signed-out user until a reload.
  _isWebAdmin=false;
  _syncAdminRcControls();   // End button + Add someone go with it
  const ac=document.getElementById("admin-card");if(ac)ac.classList.add("hidden");
  const dac=document.getElementById("dues-admin-card");if(dac)dac.classList.add("hidden");_syncDuesJump();
  const nb=document.getElementById("admin-nav-btn");if(nb)nb.classList.add("hidden");
  const ntr=document.getElementById("name-tag-row");if(ntr)ntr.classList.add("hidden");
  if(IS_GROUP&&!TG_NAME){
    const pr=document.getElementById("identity-picker-row");if(pr)pr.classList.remove("hidden");
    const nir=document.getElementById("name-input-row");if(nir)nir.classList.add("hidden");
  }
  renderIdentity();
  if(typeof detectCurrentVote==="function")detectCurrentVote();
  // What was theirs alone comes off the screen too: balance, stats, recap.
  _syncViewTabs();
  if(IS_GROUP){_duesMemberData=null;loadDuesSection().catch(()=>{});loadWebStats();
    const rc=document.getElementById("recap-card");if(rc){rc.innerHTML="";rc.classList.add("hidden");}}
  if(msg)toast(msg,3000);
}

window.toggleAcctMenu=function(ev){
  if(ev)ev.stopPropagation();
  const menu=document.getElementById("acct-menu");
  if(!menu)return;
  if(menu.classList.contains("hidden"))openAcctMenu();
  else closeAcctMenu();
};

function openAcctMenu(){
  const menu=document.getElementById("acct-menu");
  if(!menu)return;
  renderAcctMenu();
  menu.classList.remove("hidden");
  const btn=document.getElementById("acct-btn");
  if(btn)btn.setAttribute("aria-expanded","true");
  if(!document.getElementById("acct-backdrop")){
    const bd=document.createElement("div");
    bd.id="acct-backdrop";bd.className="acct-backdrop";
    bd.addEventListener("click",closeAcctMenu);
    // Into the menu's OWN parent, not document.body. z-index only orders
    // elements within one stacking context, and .brand-bar is
    // position:sticky with z-index:100 — which makes it a context. The menu's
    // z-index:300 is therefore compared against its siblings inside the bar,
    // while the bar as a whole sits at 100; a backdrop appended to <body> at
    // 299 outranks the entire bar and painted over the menu. Every item was
    // then unclickable: the click landed on the backdrop, which closed the
    // menu and did nothing else, so Sign out looked broken (and so did Sign
    // in, Change name and Admin controls). Scripted .click() calls don't
    // hit-test, which is why this survived the browser checks — see the
    // elementFromPoint assertion in web_layout_check.js.
    (menu.parentNode||document.body).appendChild(bd);
  }
}

window.closeAcctMenu=function(){
  const menu=document.getElementById("acct-menu");
  if(menu)menu.classList.add("hidden");
  const btn=document.getElementById("acct-btn");
  if(btn)btn.setAttribute("aria-expanded","false");
  const bd=document.getElementById("acct-backdrop");
  if(bd)bd.remove();
};

document.addEventListener("keydown",e=>{
  if(e.key!=="Escape")return;
  closeAcctMenu();
  if(!$("account-modal").classList.contains("hidden"))closeAccount();
  if(_signinHome)closeSignIn();
  closeInstallHelp();
  closeReleaseNotes();
});

// Three states, deliberately distinct: Telegram-verified, guest (a name but no
// proof), and nothing at all.
function renderAcctMenu(){
  const menu=document.getElementById("acct-menu");
  if(!menu)return;
  const verified=!!(_verifiedUserId||(TG_NAME&&_idToken));
  const who=_verifiedName||currentName||TG_NAME||"";
  let html="";
  if(who){
    html+=`<div class="acct-menu-hdr">
      <div class="acct-menu-name">${esc(who)}</div>
      <div class="acct-menu-sub">${!verified?"👤 Guest on this device":_isLocalUid(_verifiedUserId)?"✉️ Signed in with email":"✅ Telegram verified"}</div>
    </div>`;
  }
  if(!verified){
    // openSignIn(), not startTgVerify() directly: one entry point that offers
    // every method this page supports, so "sign in" means the same thing
    // wherever it's clicked.
    //
    // Two different situations, two different words. Offering "Sign in" to
    // someone whose name is already on the page reads as though the app
    // forgot them — they HAVE signed in, as a guest. What they can still do
    // is prove it's them, which is an upgrade, not a login.
    html+=who
      ? `<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu openSignIn">✈ Verify with Telegram</button>`
      : `<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu openSignIn">✈ Sign in</button>`;
  }
  if(who&&!TG_NAME){
    html+=`<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu acctChangeName">✎ Change name</button>`;
  }
  if(_isWebAdmin){
    html+=`<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu toggleAdminPanel">⚙ Admin controls</button>`;
  }
  // A Telegram member can add an email as a second way in — the same
  // account, so signing in by email later is still them.
  if(verified&&_idToken&&_emailEnabled&&!_isLocalUid(_verifiedUserId||(TG_USER&&TG_USER.id))){
    html+=`<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu acctEmail">✉️ Email sign-in</button>`;
  }
  if(IS_GROUP&&_membership&&_membership.can_leave){
    html+=`<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu leaveThisGroup">🚪 Leave this group</button>`;
  }
  if(verified&&_idToken){
    html+=`<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu openAccount">👤 Account</button>`;
    html+=`<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu openCreateGroup">＋ Create a group</button>`;
  }
  // On a phone the header hides Help and Home to leave room for 44px touch
  // targets, so the menu has to carry them — otherwise they are simply gone.
  if(window.matchMedia&&window.matchMedia("(pointer:coarse)").matches){
    html+=`<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu navTo" data-args='["/web/"]'>🏠 All your groups</button>`;
    html+=`<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu navTo" data-args='["/help"]'>❓ Command reference</button>`;
  }
  if(_canOfferInstall()){
    html+=`<button class="acct-menu-item" role="menuitem" data-on-click="closeAcctMenu openInstallHelp">📲 Install app</button>`;
  }
  if(who||_idToken){
    html+=`<button class="acct-menu-item danger" role="menuitem" data-on-click="signOut">⏻ Sign out</button>`;
  }
  if(!html)html=`<div class="acct-menu-hdr"><div class="acct-menu-sub">Not signed in</div></div>`;
  // Light / Dark / Auto — shared with the portal menu (/shared/theme-init.js).
  if(window.rcTheme)html+=rcTheme.menuHtml();
  if(_appVersion)html+=`<div class="acct-menu-ver">RollCall v${esc(_appVersion)}</div>`;
  menu.innerHTML=html;
}

// App version for the account menu — the same number the bot's /version shows.
// Set from the release notes the footer already loads (_loadRelease): one
// call fewer on every page load than fetching /web/version for it as well.
let _appVersion=null;
function _setAppVersion(v){
  // Only a plain number ("10.6") — anything else is nothing a member can act on.
  if(v&&/^\d+(\.\d+)*$/.test(String(v))){_appVersion=String(v);renderAcctMenu();}
}

// ── Human check (services/human_check.py) ─────────────────────────────────
// Guest votes and sign-in emails need a "probably a person" pass. The server
// answers 428 without one; _humanFetch then runs the check once and retries.
// Default mode is a ~1s proof of work in the background (nothing external);
// with HUMAN_CHECK=turnstile it's Cloudflare's widget. The pass lasts 12h.
const LS_HUMAN="rc_human_pass";
let _humanPass=null;
try{_humanPass=sessionStorage.getItem(LS_HUMAN);}catch(_){}

async function _solvePow(challenge,bits){
  const enc=new TextEncoder();
  const enough=d=>{let n=0;for(const b of new Uint8Array(d)){if(b===0){n+=8;continue;}n+=Math.clz32(b)-24;break;}return n>=bits;};
  for(let base=0;base<4e6;base+=256){
    const batch=[];
    for(let i=0;i<256;i++)batch.push(crypto.subtle.digest("SHA-256",enc.encode(challenge+":"+(base+i))));
    const ds=await Promise.all(batch);
    for(let i=0;i<ds.length;i++)if(enough(ds[i]))return String(base+i);
  }
  throw new Error("Couldn't finish the check — try again.");
}

function _turnstileToken(siteKey){
  return new Promise((resolve,reject)=>{
    const run=()=>{
      let box=document.getElementById("human-check-box");
      if(!box){box=document.createElement("div");box.id="human-check-box";box.className="human-check-box";document.body.appendChild(box);}
      box.innerHTML='<div class="human-check-title">Quick check that you\'re a person</div><div id="human-check-widget"></div>';
      box.classList.remove("hidden");
      window.turnstile.render("#human-check-widget",{sitekey:siteKey,
        callback:t=>{box.classList.add("hidden");resolve(t);},
        "error-callback":()=>{box.classList.add("hidden");reject(new Error("The check didn't load — try again."));}});
    };
    if(window.turnstile){run();return;}
    const sc=document.createElement("script");
    sc.src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
    sc.async=true;sc.onload=run;sc.onerror=()=>reject(new Error("The check didn't load — try again."));
    document.head.appendChild(sc);
  });
}

async function _getHumanPass(){
  const cfg=await (await fetch("/api/v1/human/config",{signal:AbortSignal.timeout(8000)})).json();
  let body;
  if(cfg.mode==="turnstile"){
    body={turnstile_token:await _turnstileToken(cfg.site_key)};
  }else{
    const ch=await (await fetch("/api/v1/human/challenge",{signal:AbortSignal.timeout(8000)})).json();
    body={challenge:ch.challenge,nonce:await _solvePow(ch.challenge,ch.bits)};
  }
  const r=await fetch("/api/v1/human/verify",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify(body),signal:AbortSignal.timeout(15000)});
  const d=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(d.detail||"The check didn't pass — try again.");
  _humanPass=d.human_pass;
  try{sessionStorage.setItem(LS_HUMAN,_humanPass);}catch(_){}
  return _humanPass;
}

async function _humanFetch(url,opts={}){
  const withPass=()=>({...opts,headers:{...(opts.headers||{}),...(_humanPass?{"X-Human-Pass":_humanPass}:{})}});
  let res=await fetch(url,withPass());
  if(res.status!==428)return res;
  _humanPass=null;   // expired or used up: get a fresh one
  await _getHumanPass();
  return fetch(url,withPass());
}

// ── Sign-in without Telegram: email ───────────────────────────────────────
// Ids at or above 2^52 are this app's own (identity_space.py): a person who
// signed in by email and has no Telegram account.
function _isLocalUid(uid){return typeof uid==="number"&&uid>=4503599627370496;}

// Whether email sign-in is offered is deployment config: it changes only when
// the server's mail settings do. "On" is remembered for a day, so not every
// page load asks again (a page load is a dozen calls against a shared rate
// limit); "off" only for ten minutes, or the button would stay hidden for a
// day after the operator turns email on.
let _emailEnabled=false;
function _applyEmailConfig(on){
  _emailEnabled=!!on;
  document.getElementById("picker-email-btn")?.classList.toggle("hidden",!_emailEnabled);
  renderAcctMenu();
}
(function(){
  const KEY="rc_email_cfg",DAY=86400000,TEN_MIN=600000;
  try{
    const c=JSON.parse(localStorage.getItem(KEY)||"null");
    if(c&&Date.now()-c.at<(c.on?DAY:TEN_MIN)){_applyEmailConfig(c.on);return;}
  }catch(_){}
  fetch("/api/v1/auth/email/config",{signal:AbortSignal.timeout(5000)})
    .then(r=>r.ok?r.json():null)
    .then(d=>{
      if(!d)return;
      _applyEmailConfig(d.enabled);
      try{localStorage.setItem(KEY,JSON.stringify({on:!!d.enabled,at:Date.now()}));}catch(_){}
    }).catch(()=>{});
})();

window.showEmailInput=function(){
  $("identity-picker-row").classList.add("hidden");
  $("name-input-row").classList.add("hidden");
  $("email-input-row").classList.remove("hidden");
  $("email-sent-note").classList.add("hidden");
  $("email-input").focus();
};

window.sendEmailLink=async function(){
  const email=($("email-input").value||"").trim();
  if(!email){$("email-input").focus();return;}
  const btn=$("email-send-btn");btn.disabled=true;
  try{
    const r=await _humanFetch("/api/v1/auth/email/start",{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({email,...(IS_GROUP?{group_token:URL_TOKEN}:{})}),
      signal:AbortSignal.timeout(20000),
    });
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.detail||"Couldn't send the email");
    const note=$("email-sent-note");
    note.textContent=`📬 Sent to ${email}. Open the link in it on this device — it works once, for 15 minutes.`;
    note.classList.remove("hidden");
  }catch(e){toast(e.message||"Couldn't send the email",4500);}
  finally{btn.disabled=false;}
};

// After ?email_code= is redeemed (top of file).
function _afterEmailSignIn(data){
  if(_signinHome)closeSignIn();
  renderIdentity();detectCurrentVote();
  if(data.purpose==="merge_offer"){_offerMerge(data);return;}
  if(data.needs_name){_askName(data);return;}
  _emailSignedIn(data);
}
// A new account only: someone who has one is never asked again. Joining the
// group waits for it, so nobody appears there as half their email address.
function _askName(data){
  _openFormSheet({
    title:"What's your name?",
    fields:[{id:"fs-myname",label:"Your name",type:"text",value:data.guest_name||data.name}],
    note:"Shown to the groups you join.",
    submit:"Continue",
    onSubmit:async v=>{
      const r=await fetch("/api/v1/auth/account/name",{method:"POST",
        headers:{"Content-Type":"application/json","X-Identity-Token":data.id_token},
        body:JSON.stringify({name:v["fs-myname"]}),signal:AbortSignal.timeout(8000)});
      const d=await r.json().catch(()=>({}));
      if(!r.ok)throw new Error(d.detail||"Couldn't save your name");
      data.name=_verifiedName=currentName=d.name;
      localStorage.setItem(LS_TG_NAME,d.name);localStorage.setItem(LS_NAME,d.name);
      renderIdentity();
    },
    onClose:()=>_emailSignedIn(data),   // named, or closed without: signed in either way
  });
}
function _emailSignedIn(data){
  toast(data.purpose==="link"
    ?`✉️ ${data.email} added — you can now sign in with it too.`
    :data.purpose==="change"
    ?`✉️ You now sign in with ${data.email}.`
    :`✅ Signed in as ${data.name}`,4500);
  _checkWebAdmin().catch(()=>{});
  if(!URL_TOKEN)_loadHomeGroups().catch(()=>{});
  _relinkPushSubscription();
  _resumeAfterSignIn();
  // Arriving from a group's page: someone without Telegram joins it as
  // themselves (the bot can't see them, so nothing else would add them).
  if(IS_GROUP&&_isLocalUid(data.user_id)){
    fetch(`${API_GROUP}/join`,{method:"POST",
      headers:{"Content-Type":"application/json","X-Identity-Token":data.id_token},
      body:"{}",signal:AbortSignal.timeout(8000)})
      .then(r=>r.ok?r.json():null)
      .then(j=>{if(j&&j.pending)toast("🚪 You've asked to join — an admin will approve you, then you can vote.",6000);})
      .catch(()=>{})
      .finally(()=>_loadMembership(true));
  }
}

// The email being linked already has its own (email-only) account — almost
// always this same person, who signed in by email before linking. Moving it
// is explicit and can't be undone, so ask first.
async function _offerMerge(data){
  const what=data.merge_votes
    ?`${data.merge_votes} vote${data.merge_votes===1?"":"s"} in ${data.merge_groups} group${data.merge_groups===1?"":"s"}`
    :"no votes yet";
  const ok=await _confirmAction(
    `${data.email} already has its own RollCall account ("${data.merge_from_name}", ${what}).\n\n`+
    `Merge it into your Telegram account? Its votes, stats, dues and groups move to you, and the email then signs in as you. This can't be undone.`);
  if(!ok){toast("Nothing changed — the email still has its own account.",4000);return;}
  try{
    const r=await fetch("/api/v1/auth/email/merge",{method:"POST",
      headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
      body:JSON.stringify({from_user_id:data.merge_from_user_id,merge_token:data.merge_token}),
      signal:AbortSignal.timeout(20000)});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.detail||"Couldn't merge the accounts");
    toast(`✅ Merged — ${data.email} now signs in as you.`,5000);
    if(IS_GROUP)loadWebStats();
    if(!URL_TOKEN)_loadHomeGroups().catch(()=>{});
  }catch(e){toast(e.message||"Couldn't merge the accounts",5000);}
}

// Signed in by email on this device, then with Telegram: offer to make them
// one, through the same approval in Telegram as Account → Connect Telegram.
async function _offerMergeLocal(localTok){
  if(!await _confirmAction("You were signed in by email on this device.\n\nMake that account and your Telegram account one? You'll approve it in Telegram and see both accounts first."))return;
  $("account-modal").classList.remove("hidden");document.body.classList.add("modal-open");
  _connectFrom=localTok;
  _connectNote(`<p class="acct-note">Your email account can join this Telegram account. Votes, stats and dues from both are kept.</p>
    <button class="btn acct-btn-wide main" data-on-click="acctConnectTelegram">Continue in Telegram</button>`);
}

// Owners: fold an email-only account (whose whole history is in this group)
// into another member — services/account_merge.merge_in_group.
window.openAccountMerge=async function(){
  const box=document.getElementById("acct-merge-box");
  if(!box)return;
  box.innerHTML='<div class="sched-empty">Loading members…</div>';
  try{
    const res=await fetch(`${API_GROUP}/members`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Couldn't load members");
    const members=(await res.json()).members||[];
    const opt=m=>`<option value="${esc(String(m.user_id))}">${esc(m.first_name||m.username||("User "+m.user_id))}${_isLocalUid(m.user_id)?" (email)":""}</option>`;
    const locals=members.filter(m=>_isLocalUid(m.user_id));
    if(!locals.length){box.innerHTML='<div class="sched-empty">No email-only accounts in this group to merge.</div>';return;}
    box.innerHTML=`<div class="adm-row-s" style="margin:8px 0">Someone joined by email and also has another account here? Move the email account into it. Only accounts that exist in this group alone.</div>
      <label class="adm-row-s">Merge this email account</label><select id="am-from" style="width:100%;margin-bottom:6px">${locals.map(opt).join("")}</select>
      <label class="adm-row-s">into</label><select id="am-into" style="width:100%;margin-bottom:8px">${members.map(opt).join("")}</select>
      <button class="btn btn-primary" style="padding:8px 14px;font-size:.85rem" data-on-click="doAccountMerge">Merge</button>`;
  }catch(e){box.innerHTML=`<div class="sched-empty">${esc(e.message)}</div>`;}
};
window.doAccountMerge=async function(){
  const from=Number($("am-from").value), into=Number($("am-into").value);
  if(from===into){toast("Pick two different people",3000);return;}
  const name=id=>($("am-into").querySelector(`option[value="${id}"]`)||{}).textContent||"them";
  if(!await _confirmAction(`Merge ${name(from)} into ${name(into)}? Votes, stats and dues move over. This can't be undone.`))return;
  try{
    const r=await fetch(`${API_GROUP}/accounts/merge`,{method:"POST",
      headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
      body:JSON.stringify({from_user_id:from,into_user_id:into}),signal:AbortSignal.timeout(20000)});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.detail||"Couldn't merge");
    toast("✅ Accounts merged",3000);
    document.getElementById("acct-merge-box").innerHTML="";
    loadAdminsPanel();
  }catch(e){toast(e.message||"Couldn't merge",5000);}
};

window.acctEmail=async function(){
  try{
    const r=await fetch("/api/v1/auth/email/me",{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.detail||"Couldn't load your account");
    if(d.email){
      if(!d.can_unlink){toast(`Signed in with ${d.email}`,3500);return;}
      if(!await _confirmAction(`${d.email} is a sign-in for this account.\n\nRemove it? You'll still sign in with Telegram.`))return;
      const u=await fetch("/api/v1/auth/email/unlink",{method:"POST",headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
      if(!u.ok)throw new Error((await u.json().catch(()=>({}))).detail||"Couldn't remove it");
      toast("Email sign-in removed",3000);
      return;
    }
    _openFormSheet({
      title:"✉️ Add email sign-in",
      fields:[{id:"fs-email",label:"Email",type:"email",placeholder:"you@example.com"}],
      note:"We'll email a link to confirm it. After that, signing in with this email is this same account — your votes, stats and dues.",
      submit:"Send link",
      onSubmit:async v=>{
        const r2=await fetch("/api/v1/auth/email/link",{method:"POST",
          headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
          body:JSON.stringify({email:v["fs-email"],...(IS_GROUP?{group_token:URL_TOKEN}:{})}),
          signal:AbortSignal.timeout(20000)});
        const d2=await r2.json().catch(()=>({}));
        if(!r2.ok)throw new Error(d2.detail||"Couldn't send the email");
        toast(`📬 Check ${v["fs-email"]} for the link`,4500);
      },
    });
  }catch(e){toast(e.message||"Something went wrong",4000);}
};

// ── Account sheet (services/account.py) ───────────────────────────────────
// What Telegram does for its members, for everyone: the sign-in email, when
// emails go out, ending other sessions, and (email-only) deleting the account.
const _NOTIFY_LABELS={auto:"Only if notifications are off here",always:"Always",off:"Never"};
window.openAccount=async function(){
  if(!_idToken){openSignIn();return;}
  _stopConnect();_connectFrom=null;
  const modal=$("account-modal"),body=$("account-body");
  body.innerHTML='<div class="sched-empty">Loading…</div>';
  modal.classList.remove("hidden");document.body.classList.add("modal-open");
  try{
    const r=await fetch("/api/v1/auth/account",{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    const a=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(a.detail||"Couldn't load your account");
    let h=`<div class="acct-row"><div class="acct-row-k">Signed in as</div><div class="acct-row-v">${esc(a.name||"")}</div></div>`;
    h+=`<div class="acct-row"><div class="acct-row-k">Sign-in email</div><div class="acct-row-v">${a.email?esc(a.email):"None"}</div></div>`;
    h+=`<div class="acct-row"><div class="acct-row-k">Telegram</div><div class="acct-row-v">${a.email_only?"Not connected":"Connected"}</div></div>`;
    if(a.email_only)h+=`<button class="btn acct-btn-wide main" data-on-click="acctConnectTelegram">Connect Telegram</button>
      <p class="acct-note">Use Telegram too? Make both accounts one: votes, stats and dues from both are kept.</p>`;
    if(a.email_enabled){
      if(a.email)h+=`<button class="btn acct-btn-wide" data-on-click="acctChangeEmail">Change email</button>`;
      else if(!a.email_only)h+=`<button class="btn acct-btn-wide main" data-on-click="closeAccount acctEmail">Add email sign-in</button>
        <p class="acct-note">Already used an email here? Add the same one: we'll offer to join the two accounts, keeping votes, stats and dues from both.</p>`;
      if(a.email&&a.has_telegram)h+=`<button class="btn acct-btn-wide" data-on-click="closeAccount acctEmail">Remove email sign-in</button>`;
    }
    if(a.email_notify){
      h+=`<label class="acct-row-k" for="acct-notify" style="display:block;margin-top:14px">Email me about games, waitlist, reminders and dues</label>
        <select id="acct-notify" data-on-change="acctSetNotify">${Object.entries(_NOTIFY_LABELS).map(([k,v])=>`<option value="${k}"${a.email_notify===k?" selected":""}>${esc(v)}</option>`).join("")}</select>`;
    }
    h+=`<button class="btn acct-btn-wide" data-on-click="acctSignOutEverywhere">Sign out on all other devices</button>`;
    if(a.can_delete)h+=`<button class="btn acct-btn-wide danger" data-on-click="acctDelete">Delete account</button>`;
    body.innerHTML=h;
  }catch(e){body.innerHTML=`<div class="sched-empty">${esc(e.message)}</div>`;}
};
window.closeAccount=function(){
  _stopConnect();_connectFrom=null;
  $("account-modal").classList.add("hidden");document.body.classList.remove("modal-open");
};
// ── Connect Telegram (an email account joins the person's Telegram one) ────
// A handshake (services/email_auth.connect): the page asks as the email
// account, Telegram names it and asks to approve, and "Merge accounts" here
// is the last word. Until then nothing changes and this device stays signed
// in as it was — the approval signs nobody in.
let _connect=null;       // {code, timer, stop, tg}
let _connectFrom=null;   // the email sign-in asking, when it's no longer this page's own
const _connectHdrs=()=>({"Content-Type":"application/json","X-Identity-Token":_connectFrom||_idToken});
function _stopConnect(){
  if(_connect){clearInterval(_connect.timer);clearTimeout(_connect.stop);}
  _connect=null;
}
const _games=(v,g)=>v?`${v} game${v===1?"":"s"} in ${g} group${g===1?"":"s"}`:"No games yet";
function _connectNote(html,again){
  $("account-body").innerHTML=html+(again?`<button class="btn acct-btn-wide main" data-on-click="acctConnectTelegram">Try again</button>`:"")
    +`<button class="btn acct-btn-wide" data-on-click="openAccount">Back</button>`;
}
window.acctConnectTelegram=async function(){
  _stopConnect();
  // Claim the tab while the tap still counts (see startTgVerify).
  let win=null;
  try{win=window.open("","_blank");}catch(_){}
  _connectNote(`<p class="acct-note">Opening Telegram…</p>`);
  try{
    const r=await fetch("/api/v1/auth/account/connect/start",{method:"POST",
      headers:_connectHdrs(),signal:AbortSignal.timeout(8000)});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.detail||"Couldn't reach Telegram. Try again in a minute.");
    if($("account-modal").classList.contains("hidden")){if(win)win.close();return;}
    if(win){try{win.location.href=d.deep_link;}catch(_){win=null;}}
    _connectNote(`<p class="acct-note">In Telegram, tap <b>Start</b>, then <b>Yes, connect</b>. Then come back here: you'll see both accounts before anything changes.</p>
      <a class="btn acct-btn-wide main" href="${esc(d.deep_link)}" target="_blank" rel="noopener">Open Telegram</a>
      <p class="acct-note" role="status">Waiting for Telegram…</p>`);
    _connect={code:d.code,timer:setInterval(_pollConnect,2000),
      stop:setTimeout(()=>{_stopConnect();_connectNote(`<p class="acct-note">That took too long, so the link expired. Nothing was changed.</p>`,true);},600000)};
  }catch(e){
    if(win){try{win.close();}catch(_){}}
    _connectNote(`<p class="acct-note warn">${esc(e.message||"Something went wrong")}</p>`,true);
  }
};
async function _pollConnect(){
  const c=_connect;
  if(!c||c.busy)return;
  c.busy=true;
  try{
    const r=await fetch(`/api/v1/auth/tg-verify/status/${c.code}`,{signal:AbortSignal.timeout(5000)});
    if(_connect!==c)return;
    if(r.status===404||r.status===410){
      _stopConnect();_connectNote(`<p class="acct-note">Cancelled in Telegram, or the link expired. Nothing was changed.</p>`,true);return;
    }
    if(!r.ok)return;
    const tg=await r.json();
    if(!tg.verified||!tg.approval)return;
    clearInterval(c.timer);clearTimeout(c.stop);c.tg=tg;
    await _reviewConnect(c);
  }catch(_){/* a hiccup: the next poll asks again */}
  finally{c.busy=false;}
}
async function _reviewConnect(c){
  try{
    const r=await fetch("/api/v1/auth/account/connect/preview",{method:"POST",
      headers:_connectHdrs(),body:JSON.stringify({approval:c.tg.approval}),signal:AbortSignal.timeout(10000)});
    const p=await r.json().catch(()=>({}));
    if(_connect!==c)return;
    if(!r.ok)throw new Error(p.detail||"Couldn't compare the two accounts");
    const who=esc(c.tg.name||p.into_name||"Telegram")+(c.tg.username?` (@${esc(c.tg.username)})`:"");
    const rows=`<div class="acct-row"><div class="acct-row-k">Email account</div><div class="acct-row-v">${esc(p.email||"")}<br/>${_games(p.votes,p.groups)}</div></div>
      <div class="acct-row"><div class="acct-row-k">Telegram account</div><div class="acct-row-v">${who}<br/>${_games(p.into_votes,p.into_groups)}</div></div>`;
    const stuck=p.problems||[];
    $("account-body").innerHTML=rows+(stuck.length
      ?stuck.map(t=>`<p class="acct-note warn">${esc(t)}</p>`).join("")+`<button class="btn acct-btn-wide main" data-on-click="acctRecheck">Check again</button>`
      :`<p class="acct-note">They become one account: votes, stats, dues, groups and admin roles from both are kept. If both answered the same game, the one you played counts. You can then sign in with either.</p>
        <p class="acct-note">This can't be undone.</p>
        <button class="btn acct-btn-wide main" id="acct-merge-btn" data-on-click="acctMerge">Merge accounts</button>`)
      +`<button class="btn acct-btn-wide" data-on-click="openAccount">Not now</button>`;
  }catch(e){if(_connect===c)_connectNote(`<p class="acct-note warn">${esc(e.message)}</p>`,true);}
}
window.acctRecheck=function(){if(_connect&&_connect.tg)_reviewConnect(_connect);};
window.acctMerge=async function(){
  const c=_connect,btn=$("acct-merge-btn");
  if(!c||!c.tg||!btn)return;
  btn.disabled=true;btn.textContent="Merging…";
  try{
    const r=await fetch("/api/v1/auth/account/connect/merge",{method:"POST",
      headers:_connectHdrs(),body:JSON.stringify({approval:c.tg.approval}),signal:AbortSignal.timeout(30000)});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.detail||"Couldn't merge the accounts. Nothing was changed.");
    const tg={user_id:d.user_id,name:c.tg.name||d.name,username:c.tg.username,id_token:d.id_token};
    closeAccount();
    _idToken=null;_verifiedUserId=null;     // or adopting would offer the merge again
    _adoptVerifiedIdentity(tg);
    toast("Accounts merged. Sign in with Telegram or your email.",5000);
    if(IS_GROUP)loadWebStats();
  }catch(e){
    btn.disabled=false;btn.textContent="Merge accounts";
    toast(e.message||"Couldn't merge the accounts",6000);
  }
};
window.acctSetNotify=async function(){
  const pref=$("acct-notify").value;
  try{
    const r=await fetch("/api/v1/auth/account/email-notify",{method:"POST",
      headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
      body:JSON.stringify({pref}),signal:AbortSignal.timeout(8000)});
    if(!r.ok)throw new Error((await r.json().catch(()=>({}))).detail||"Couldn't save");
    toast(pref==="off"?"No more notification emails":"Saved",2500);
  }catch(e){toast(e.message||"Couldn't save",4000);}
};
window.acctChangeEmail=function(){
  closeAccount();
  _openFormSheet({
    title:"✉️ Change sign-in email",
    fields:[{id:"fs-newemail",label:"New email",type:"email",placeholder:"you@example.com"}],
    note:"We'll email a link to the new address. Open it on this device to switch — your account, votes and groups stay the same. Your old address is told when it's done.",
    submit:"Send link",
    onSubmit:async v=>{
      const r=await fetch("/api/v1/auth/account/email/change",{method:"POST",
        headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
        body:JSON.stringify({email:v["fs-newemail"],...(IS_GROUP?{group_token:URL_TOKEN}:{})}),
        signal:AbortSignal.timeout(20000)});
      const d=await r.json().catch(()=>({}));
      if(!r.ok)throw new Error(d.detail||"Couldn't send the email");
      toast(`📬 Check ${v["fs-newemail"]} for the link`,4500);
    },
  });
};
window.acctSignOutEverywhere=async function(){
  if(!await _confirmAction("Sign out everywhere else?\n\nEvery other phone or browser signed in to this account is signed out. This one stays signed in."))return;
  try{
    const r=await fetch("/api/v1/auth/account/sign-out-everywhere",{method:"POST",
      headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.detail||"Couldn't sign out other devices");
    _idToken=d.id_token;localStorage.setItem(LS_ID_TOKEN,_idToken);
    closeAccount();
    toast("✅ Signed out everywhere else",3500);
  }catch(e){toast(e.message||"Couldn't sign out other devices",4000);}
};
window.acctDelete=async function(){
  closeAccount();
  if(!await _confirmAction("Delete your RollCall account?\n\nYour email, name and sign-ins are removed and you leave every group. Past games, stats and money records stay in each group's history. This can't be undone."))return;
  _openFormSheet({
    title:"Delete account",
    fields:[{id:"fs-delete",label:"Type DELETE to confirm",type:"text",placeholder:"DELETE"}],
    note:"After this, signing in with the same email starts a brand-new account.",
    submit:"Delete my account",
    onSubmit:async v=>{
      const r=await fetch("/api/v1/auth/account/delete",{method:"POST",
        headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
        body:JSON.stringify({confirm:v["fs-delete"]}),signal:AbortSignal.timeout(15000)});
      const d=await r.json().catch(()=>({}));
      if(!r.ok)throw new Error(d.detail||"Couldn't delete the account");
      _signOutHere("Your account was deleted");
    },
  });
};
// ?welcome=1 — a group was just created here: say what to do next.
// ?create=1 — "Create your own group" from another group's page.
(function(){
  try{
    const p=new URLSearchParams(window.location.search);
    const welcome=p.get("welcome")==="1", create=p.get("create")==="1";
    if(!welcome&&!create)return;
    p.delete("welcome");p.delete("create");
    const qs=p.toString();
    history.replaceState(null,"",window.location.pathname+(qs?"?"+qs:""));
    if(welcome&&IS_GROUP)setTimeout(()=>toast("🎉 Your group is ready. Invite people with 🔗 Invite people, then start your first rollcall.",7000),600);
    if(create&&!URL_TOKEN)setTimeout(()=>openCreateGroup(),400);
  }catch(_){}
})();

// ?account=1 — the "Email settings" link in notification emails.
(function(){
  try{
    const p=new URLSearchParams(window.location.search);
    if(p.get("account")!=="1")return;
    p.delete("account");
    const qs=p.toString();
    history.replaceState(null,"",window.location.pathname+(qs?"?"+qs:""));
    setTimeout(()=>{if(_idToken)openAccount();else{toast("Sign in to change your email settings",4000);openSignIn();}},400);
  }catch(_){}
})();

// ?signin=email — "Sign in with email" on My Groups (/portal/), which has no
// form of its own. Goes back there once signed in (_resumeAfterSignIn).
(function(){
  try{
    const p=new URLSearchParams(window.location.search);
    if(p.get("signin")!=="email")return;
    p.delete("signin");
    const qs=p.toString();
    history.replaceState(null,"",window.location.pathname+(qs?"?"+qs:""));
    if(_idToken){window.location.replace("/portal/");return;}
    localStorage.setItem(LS_AFTER_SIGNIN,"portal");
    setTimeout(()=>{openSignIn();if(_signinHome)showEmailInput();},400);
  }catch(_){}
})();

// ── Create a group (no Telegram chat needed) ──────────────────────────────
// Something the visitor asked for that needed a sign-in first: done once
// they're signed in (the email link reopens the page, so it's remembered).
function _resumeAfterSignIn(){
  let want=null;
  try{want=localStorage.getItem(LS_AFTER_SIGNIN);localStorage.removeItem(LS_AFTER_SIGNIN);}catch(_){}
  if(want==="create_group"&&!URL_TOKEN&&_idToken)setTimeout(()=>openCreateGroup(),300);
  if(want==="portal"&&!URL_TOKEN&&_idToken)window.location.href="/portal/";
}
window.openCreateGroup=function(){
  if(!_idToken){
    try{localStorage.setItem(LS_AFTER_SIGNIN,"create_group");}catch(_){}
    toast("Sign in first — then you'll create your group.",3500);openSignIn();return;
  }
  let tz="Asia/Kolkata";
  try{tz=Intl.DateTimeFormat().resolvedOptions().timeZone||tz;}catch(_){}
  _openFormSheet({
    title:"＋ Create a group",
    fields:[
      {id:"fs-gname",label:"Group name",type:"text",placeholder:"Sunday Football"},
      {id:"fs-tz",label:"Timezone",type:"text",value:tz},
    ],
    note:"Lives on the web: share its link, members vote here, you're its owner. You can add admins from Admin controls.",
    submit:"Create",
    onSubmit:async v=>{
      const r=await fetch("/api/v1/web/groups",{method:"POST",
        headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
        body:JSON.stringify({name:v["fs-gname"],timezone:v["fs-tz"],...(_verifiedName?{your_name:_verifiedName}:{})}),
        signal:AbortSignal.timeout(10000)});
      const d=await r.json().catch(()=>({}));
      if(!r.ok)throw new Error(d.detail||"Couldn't create the group");
      window.location.href=`/web/group/${d.group_token}?welcome=1`;
    },
  });
};

// ── Form sheet ────────────────────────────────────────────────────────────
let _formSheet=null;
function _openFormSheet(cfg){
  _formSheet=cfg;
  $("form-title").textContent=cfg.title;
  $("form-body").innerHTML=cfg.fields.map(f=>
    `<label for="${esc(f.id)}">${esc(f.label)}</label><input id="${esc(f.id)}" type="${esc(f.type||"text")}" maxlength="${f.type==="email"?254:64}" placeholder="${esc(f.placeholder||"")}" value="${esc(f.value||"")}"/>`).join("");
  $("form-note").textContent=cfg.note||"";
  $("form-submit").textContent=cfg.submit||"OK";
  $("form-submit").disabled=false;
  $("form-modal").classList.remove("hidden");
  document.body.classList.add("modal-open");
  const first=$("form-body").querySelector("input");if(first)first.focus();
}
window.closeFormSheet=function(){
  $("form-modal").classList.add("hidden");
  document.body.classList.remove("modal-open");
  const done=_formSheet&&_formSheet.onClose;
  _formSheet=null;
  if(done)done();
};
window.submitFormSheet=async function(){
  if(!_formSheet)return;
  const v={};
  for(const f of _formSheet.fields){
    v[f.id]=($(f.id).value||"").trim();
    if(!v[f.id]){$(f.id).focus();return;}
  }
  const btn=$("form-submit");btn.disabled=true;
  try{await _formSheet.onSubmit(v);closeFormSheet();}
  catch(e){toast(e.message||"Something went wrong",4500);btn.disabled=false;}
};

// Calls the flow directly. It must NOT click #name-change-btn any more —
// that button now opens this very menu, so clicking it from a menu item
// would just reopen the menu instead of changing anything.
window.acctChangeName=function(){_doChangeName();};

// The single sign-in entry point. Every "sign in" affordance on the page
// routes here — the header menu, the signed-out admin note, and the identity
// card itself — so they can't drift into offering different methods or
// different wording. Reveals the chooser (Telegram / Guest, plus the QR
// widget when Telegram isn't on this device) rather than committing the user
// to one method, which is what the bare startTgVerify() calls used to do.
window.openSignIn=function(){
  closeAcctMenu();
  if(_verifiedUserId||(TG_NAME&&_idToken)){
    toast("You're already signed in",2200);
    return;
  }
  const modal=document.getElementById("signin-modal");
  const body=document.getElementById("signin-body");
  if(!modal||!body){return;}
  if(_signinHome)return;                       // already open
  _signinHome=[];
  SIGNIN_ROWS.forEach(id=>{
    const el=document.getElementById(id);
    if(!el)return;
    _signinHome.push({el,parent:el.parentNode,next:el.nextSibling});
    body.appendChild(el);
  });
  // Start on the chooser; the guest name input is one tap away from there.
  // The inline prompt is what opened this, so it stands down while it's up.
  const prompt=document.getElementById("signin-prompt-row");
  if(prompt)prompt.classList.add("hidden");
  const picker=document.getElementById("identity-picker-row");
  const nameRow=document.getElementById("name-input-row");
  if(picker)picker.classList.remove("hidden");
  if(nameRow)nameRow.classList.add("hidden");
  document.getElementById("email-input-row")?.classList.add("hidden");
  document.getElementById("picker-email-btn")?.classList.toggle("hidden",!_emailEnabled);
  // The Login Widget is the answer to "Telegram isn't on this device", so it
  // belongs with the other choices. Load it, but leave the reveal to
  // _loadLoginWidget — it only shows the block once there's a working button
  // in it, so an unconfigured deployment shows two clean choices, not three
  // with one broken.
  if(typeof _loadLoginWidget==="function")_loadLoginWidget();
  _syncIdentityCardVisibility();
  modal.classList.remove("hidden");
  document.body.classList.add("modal-open");
  const first=document.getElementById("picker-tg-btn");
  if(first)first.focus();
};

// Puts every borrowed row back where it came from, then lets renderIdentity()
// decide what the identity card should show — so closing the dialog can't
// leave the inline strip in a state the page never chose.
window.closeSignIn=function(){
  const modal=document.getElementById("signin-modal");
  if(modal)modal.classList.add("hidden");
  document.body.classList.remove("modal-open");
  if(_signinHome){
    _signinHome.forEach(({el,parent,next})=>{
      if(parent)parent.insertBefore(el,next);
    });
    _signinHome=null;
  }
  renderIdentity();
};

// Keeps the header chip in sync with whatever identity render just happened.
function renderAcctControl(){
  // Sign-in state changed: the members-only activity card follows it.
  if(IS_GROUP&&groupData){if(!_idToken){_actOpen=false;_actItems=null;}_syncActivityCard();}
  const av=document.getElementById("acct-av");
  const label=document.getElementById("acct-label");
  if(!av||!label)return;
  const verified=!!(_verifiedUserId||(TG_NAME&&_idToken));
  const who=_verifiedName||currentName||TG_NAME||"";
  if(who){
    av.textContent=(who[0]||"?").toUpperCase();
    av.style.background=typeof avColor==="function"?avColor(who):"";
    label.textContent=who.length>12?who.slice(0,11)+"…":who;
    const btn=document.getElementById("acct-btn");
    if(btn)btn.title=verified?`Signed in as ${who} (${_isLocalUid(_verifiedUserId)?"by email":"Telegram verified"})`:`${who} — guest on this device`;
  }else{
    av.textContent="?";
    av.style.background="";
    label.textContent="Sign in";
    const btn=document.getElementById("acct-btn");
    if(btn)btn.title="Sign in";
  }
  // Re-render an open menu in place so it can't show stale state.
  const menu=document.getElementById("acct-menu");
  if(menu&&!menu.classList.contains("hidden"))renderAcctMenu();
}

window.showGuestInput=function(){
  $("identity-picker-row").classList.add("hidden");
  $("email-input-row")?.classList.add("hidden");
  $("name-input-row").classList.remove("hidden");
  $("name-back-row")?.classList.remove("hidden");
  $("name-input").focus();
};
window.showIdentityPicker=function(){
  $("name-input-row").classList.add("hidden");
  $("email-input-row")?.classList.add("hidden");
  $("identity-picker-row").classList.remove("hidden");
};

// ── Vote detection ─────────────────────────────────────────────────────────
// Which list "you" are on. A signed-in member is found by their Telegram id:
// their entry may read "Priya (@priya)" once a guest Priya exists, and a
// name match would then show the GUEST's vote as theirs. Anyone else is
// matched by name against guest entries only — a vote from this page without
// a sign-in is a guest entry, so a real member's vote under the same name is
// not "yours" (showing it made an unverified visitor think they were IN when
// their tap would add a separate guest). The waitlist counts too: someone
// who taps IN on a full game is WAITING, and used to see no status at all.
function _isMyEntry(u){
  const uid=_verifiedUserId||(TG_USER&&TG_USER.id)||null;
  return (uid&&u.user_id===uid)||(u.is_proxy&&u.name.toLowerCase()===currentName.toLowerCase());
}
let currentWaitPos=0;
function detectCurrentVote(){
  currentVote=null;currentWaitPos=0;
  if(!activeRcData||!currentName){renderVoteUI();return;}
  const uid=_verifiedUserId||(TG_USER&&TG_USER.id)||null;
  const lists=[["in",activeRcData.in],["waiting",activeRcData.waiting||[]],
               ["out",activeRcData.out],["maybe",activeRcData.maybe]];
  // A real-id match beats a leftover guest entry under the same name.
  const hit=(uid&&lists.find(([,l])=>l.some(u=>u.user_id===uid)))
          ||lists.find(([,l])=>l.some(_isMyEntry));
  if(hit){
    currentVote=hit[0];
    if(currentVote==="waiting")currentWaitPos=hit[1].findIndex(_isMyEntry)+1;
  }
  renderVoteUI();
}

const VOTE_ICONS={in:"✅",out:"❌",maybe:"🤔",waiting:"⏳"};

function renderVoteUI(){
  const hasName=!!currentName&&!!activeRcData;
  const statusRow=$("vote-status-row");
  if(currentVote&&hasName){
    statusRow.innerHTML=`<div class="vote-status ${currentVote}">
      <span class="vs-label">${VOTE_ICONS[currentVote]} ${currentVote==="waiting"
        ?`You're on the <strong>WAITLIST</strong>${currentWaitPos?` (#${currentWaitPos})`:""}`
        :`You're <strong>${currentVote.toUpperCase()}</strong>`}</span>
      <span class="vs-change">Change vote ↓</span>
    </div>`;
    $("vote-hint").style.display="none";
  }else if(hasName){
    statusRow.innerHTML="";
    $("vote-hint").style.display="block";
  }else{
    statusRow.innerHTML="";
    $("vote-hint").style.display="none";
  }
  // Comment row: show once user has a name and there's an active rollcall
  const cr=$("comment-row");
  if(cr)cr.classList.toggle("hidden",!hasName);
  ["btn-in","btn-out","btn-maybe"].forEach(id=>{
    const btn=$(id);
    btn.disabled=!hasName||voting;
    btn.classList.toggle("active",!voting&&currentVote===btn.dataset.vote);
  });
}

// ── Vote ───────────────────────────────────────────────────────────────────
let _spinBtn=null;

async function castVote(voteType){
  if(!currentName||voting||!activeRcData)return;
  const token=activeRcData.web_token;
  if(!token){toast("This rollcall can't be voted on via web.");return;}
  const comment=($("comment-input")?.value||"").trim()||null;

  // Inside Telegram the identity proof is fetched in the background; if the
  // user taps before it lands, finish it first so the vote attributes to their
  // real account instead of falling back to a name-only proxy entry.
  if(tg&&tg.initData&&!_idToken){try{await _miniappAuth();}catch(_){}}

  voting=true;
  // Show spinner on the tapped button
  _spinBtn=$({"in":"btn-in","out":"btn-out","maybe":"btn-maybe"}[voteType]);
  if(_spinBtn)_spinBtn.classList.add("spinning");
  renderVoteUI();

  const ac=new AbortController();
  const _tid=setTimeout(()=>ac.abort(),30000);
  try{
    const _hdrs={"Content-Type":"application/json"};
    if(_maToken)_hdrs["Authorization"]="Bearer "+_maToken;
    const res=await _humanFetch("/api/v1/web/"+token+"/vote",{
      method:"POST",signal:ac.signal,headers:_hdrs,
      body:JSON.stringify({
        name:currentName,vote:voteType,surface:_surface(),
        ...(_idToken?{id_token:_idToken}:{}),
        // Username sent so server can format "First (@handle)" when a proxy
        // with the same first name exists (tg-verify stores _verifiedUsername;
        // Mini App has it from the SDK).
        ...((_verifiedUsername||TG_USER?.username)?{username:_verifiedUsername||TG_USER?.username}:{}),
        ...(comment?{comment}:{})
      })
    });
    clearTimeout(_tid);
    if(!res.ok){
      const d=await res.json().catch(()=>({}));
      const msg=d.detail||"Vote failed";
      if(res.status===404){showError("This rollcall has ended.");return;}
      throw new Error(msg);
    }
    const updated=await res.json();
    if($("comment-input"))$("comment-input").value="";
    _rollcallChanged(updated);
  }catch(err){
    clearTimeout(_tid);
    if(err.name==="AbortError"){toast("Vote timed out — server is busy. Try again.",4000);return;}
    toast(err.message||"Could not cast vote — try again.");
  }
  finally{
    voting=false;
    if(_spinBtn)_spinBtn.classList.remove("spinning");
    _spinBtn=null;
    renderVoteUI();
  }
}
$("btn-in").addEventListener("click",()=>castVote("in"));
$("btn-out").addEventListener("click",()=>castVote("out"));
$("btn-maybe").addEventListener("click",()=>castVote("maybe"));

// ── Avatar ─────────────────────────────────────────────────────────────────
const AV_COLORS=["#4f46e5","#0891b2","#16a34a","#d97706","#7c3aed","#0284c7","#059669","#b45309"];
function avColor(name){let h=0;for(const c of String(name))h=(h*31+c.charCodeAt(0))>>>0;return AV_COLORS[h%AV_COLORS.length];}

// ── Countdown ──────────────────────────────────────────────────────────────
function formatCountdown(epoch){
  if(!epoch)return null;
  const diff=Math.floor(epoch*1000-Date.now());
  if(diff<=0)return null;
  const h=Math.floor(diff/3600000);
  const m=Math.floor((diff%3600000)/60000);
  if(h>72)return`in ${Math.floor(h/24)}d`;
  if(h>=1)return`in ${h}h ${m}m`;
  return`in ${m}m`;
}

// ── Render rollcall ────────────────────────────────────────────────────────
function renderCapBar(rc){
  const inCount=rc.in.length;
  if(rc.limit){
    $("cap-row").classList.remove("hidden");
    const pct=Math.min(100,Math.round(inCount/rc.limit*100));
    $("cap-fill").style.width=pct+"%";
    const rem=rc.limit-inCount;
    $("cap-text").textContent=rem>0?`${inCount}/${rc.limit} — ${rem} spot${rem===1?"":"s"} left`:`${inCount}/${rc.limit} — Full`;
    $("cap-fill").style.background=rem<=0?"var(--maybe)":"var(--in)";
  }else{$("cap-row").classList.add("hidden");}
}

function renderRcMeta(rc){
  const meta=[];
  if(rc.finalize_date){
    const cd=formatCountdown(rc.finalize_epoch);
    const cdHtml=cd?`<span class="cd-pill${cd.includes("m")&&!cd.includes("h")?" soon":""}">${esc(cd)}</span>`:"";
    meta.push("🕐 Closes: "+esc(rc.finalize_date)+(cdHtml?" "+cdHtml:""));
  }
  if(rc.location)meta.push("📍 "+esc(rc.location));
  if(rc.fee){
    // rc.fee is the TOTAL event cost (set via /event_fee) — it was
    // mislabeled "/person" here. Mirror the Telegram panel's "Event Fee" +
    // "Individual Fee" pair: show the total, plus the live per-head split
    // once someone's actually IN — worked out by the server
    // (models.per_head_fee), which reads fee text the way dues does.
    let feeLine=`<strong style="color:var(--accent)">💰 Fee: ${esc(rc.fee)} total</strong>`;
    if(rc.fee_per_head)
      feeLine+=` <span style="opacity:.75;font-weight:500">(${esc(_cur.symbol)}${esc(rc.fee_per_head)}/person)</span>`;
    meta.push(feeLine);
  }
  if(rc.weather)meta.push(esc(rc.weather.split("\n").pop()));
  if(rc.location&&rc.finalize_date&&_idToken){
    meta.push(`<button class="btn btn-secondary" style="padding:4px 10px;font-size:.8rem" data-on-click="checkRcWeather" data-args="${rcArgs(rc.rollcall_id)}">🌦 Check forecast</button>`);
  }
  $("rc-meta").innerHTML=meta.map(m=>`<span>${m}</span>`).join("<br/>");
}

window.checkRcWeather=async function(rcId){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);return;}
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/rollcalls/${encodeURIComponent(rcId)}/weather`,
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(20000)});
    const d=await res.json().catch(()=>({}));
    if(!res.ok)throw new Error(d.detail||"Could not get the forecast");
    if(d.ok&&activeRcData&&activeRcData.rollcall_id===rcId){activeRcData.weather=d.text;renderRcMeta(activeRcData);}
    toast(d.text.split("\n").pop(),6000);
  }catch(e){toast(e.message||"Could not get the forecast",3500);}
};

async function loadMyRecap(){
  const card=document.getElementById("recap-card");
  if(!card)return;
  if(!_idToken){card.classList.add("hidden");return;}
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/recap`,
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)throw new Error("recap");
    const d=await res.json();
    if(!d.games_total){card.classList.add("hidden");return;}
    card.innerHTML=`<div style="font-weight:700;font-size:1rem;margin-bottom:8px">🏅 Your recap</div>`+
      `<div style="white-space:pre-line;font-size:.9rem;line-height:1.6">${esc(d.text.split("\n").slice(2).join("\n"))}</div>`;
    card.classList.remove("hidden");
  }catch(_){card.classList.add("hidden");}
}

// Live countdown: refresh the meta row every 30s so the "in Xh Ym" pill
// stays accurate while the tab sits open. Meta-only — doesn't touch lists
// or vote state, so it can't disrupt an in-progress interaction.
setInterval(()=>{
  if(activeRcData&&activeRcData.finalize_epoch)renderRcMeta(activeRcData);
},30000);

// Same idea for the templates/schedules list's countdown pills — only
// re-renders while that section is actually open, and only touches its
// own DOM subtree (no lists/vote state involved there either).
setInterval(()=>{
  if(_templatesScheduleOpen&&_templatesCache)renderTemplatesSchedule();
},60000);

// A reply carrying one rollcall's new state (a vote, an admin's change).
// Stored on the rollcall it is FOR — someone can switch tabs while the reply
// is on its way, and writing it to whichever tab is showing put one game's
// lists under another game's tab. Redrawn only if that game is on screen.
let _changedAt=0;
function _rollcallChanged(updated){
  _changedAt=Date.now();
  if(IS_GROUP&&groupData){
    const i=groupData.rollcalls.findIndex(r=>r.rollcall_id===updated.rollcall_id);
    if(i<0)return;                       // ended meanwhile
    groupData.rollcalls[i]=updated;
    if(activeRcData&&activeRcData.rollcall_id!==updated.rollcall_id)return;
  }
  renderRollcall(updated);
}
// ?rc=<id>&go=teams — a button in Telegram that means one game (and its team
// sheet): open there, not at the top of whichever game is first. Dropped from
// the address so a reload or a shared link is the plain page again.
let _arrival=null;
(function(){
  try{
    const p=new URLSearchParams(window.location.search);
    const rc=Number(p.get("rc"))||null, go=p.get("go");
    if(!p.has("rc")&&!p.has("go"))return;
    p.delete("rc");p.delete("go");
    const qs=p.toString();
    history.replaceState(null,"",window.location.pathname+(qs?"?"+qs:""));
    if(IS_GROUP&&(rc||go))_arrival={rc,go};
  }catch(_){}
})();
function _finishArrival(){
  const a=_arrival;_arrival=null;
  if(!a)return;
  if(a.rc&&!(groupData&&(groupData.rollcalls||[]).some(r=>r.rollcall_id===a.rc))){
    toast("That game has ended",3500);return;
  }
  if(a.go==="teams")_holdInView($("teams-card"));
}
// Scroll to a card and keep it there while cards above it are still loading
// in — until the reader scrolls themselves.
function _holdInView(el){
  if(!el||el.classList.contains("hidden"))return;
  const bar=document.querySelector("#app .brand-bar"), gap=(bar?bar.offsetHeight:0)+8;
  const go=()=>window.scrollTo(0,Math.max(0,el.getBoundingClientRect().top+window.scrollY-gap));
  go();
  if(!window.ResizeObserver)return;
  const ro=new ResizeObserver(go), ev=["wheel","touchstart","keydown","pointerdown"];
  const stop=()=>{ro.disconnect();ev.forEach(e=>window.removeEventListener(e,stop));};
  ro.observe(document.body);
  ev.forEach(e=>window.addEventListener(e,stop,{passive:true}));
  setTimeout(stop,4000);
}
window.jumpToTeams=function(){_holdInView($("teams-card"));};

// Fresh group data: stay on the game being looked at. Tabs are numbered, and
// an earlier game ending shifts every number after it.
function _adoptGroupData(d){
  const cur=activeRcData&&activeRcData.rollcall_id;
  groupData=d;
  _setCurrency(d.currency);
  const rcs=d.rollcalls||[];
  // The first data after a "?rc=" link: open on that game.
  const want=cur||(_arrival&&_arrival.rc);
  const i=want?rcs.findIndex(r=>r.rollcall_id===want):-1;
  if(i>=0)activeTabIdx=i;
  else if(cur||activeTabIdx>=rcs.length)activeTabIdx=0;
}

function renderRollcall(rc){
  activeRcData=rc;
  const totalRc=IS_GROUP&&groupData?groupData.rollcalls.length:1;
  $("rc-title").textContent=totalRc>1?`#${activeTabIdx+1} · ${rc.title}`:rc.title;
  renderRcMeta(rc);
  $("count-badge").textContent=rc.limit?rc.in.length+"/"+rc.limit+" IN":rc.in.length+" IN";

  // Label copy button for join mode
  if(!IS_GROUP){
    const cb=document.querySelector(".copy-btn");
    if(cb)cb.innerHTML='⚠ Link expires with rollcall';
  }

  renderCapBar(rc);
  $("no-rollcalls").classList.add("hidden");
  $("refresh-bar-wrap")?.classList.remove("hidden");
  $("rc-card")?.classList.remove("hidden");
  $("identity-card").classList.remove("hidden");
  // ...but only if it has a row to show — see _syncIdentityCardVisibility.
  _syncIdentityCardVisibility();
  $("vote-card").classList.remove("hidden");
  $("lists-card").classList.remove("hidden");
  _syncAdminRcControls();
  detectCurrentVote();renderLists();
  renderTeams(rc);
}

// ── Teams ── same rules as the Telegram sheet (services/teams.py): any
// signed-in member makes, reshuffles and moves until the teams lock;
// lock/unlock and publish are an admin's call (the server refuses otherwise).
function renderTeams(rc){
  const card=$("teams-card");
  if(!card)return;
  const t=rc&&rc.teams;
  $("jump-teams")?.classList.toggle("hidden",!(IS_GROUP&&t&&t.formed));
  if(!IS_GROUP||!t){_tgSwipes(true);card.classList.add("hidden");return;}
  card.classList.remove("hidden");
  const canEdit=!!_idToken&&!t.locked;
  const formBtn=(label,n)=>`<button class="btn btn-secondary teams-btn" data-on-click="teamsForm" data-args="${rcArgs(n)}">${label}</button>`;
  const sportEmoji={football:"⚽",hockey:"🏑",futsal:"🥅",basketball:"🏀",cricket:"🏏"}[(groupData&&groupData.sport)||""]||"👥";
  let h=`<div class="teams-hdr"><span class="teams-title">${sportEmoji} Teams</span>${t.locked?`<span class="teams-lock">🔒 Locked${t.locked_by==="game"?" · game time":""}</span>`:""}</div>`;
  if(!t.formed){
    _tgSwipes(true);
    h+=`<p class="teams-sub">No teams yet · ${t.players_in} IN. Players are split at random.</p>`;
    if(_idToken){
      h+=`<div class="teams-actions">${formBtn("Make 2 teams",2)}${formBtn("3 teams",3)}${formBtn("4 teams",4)}</div>`;
    }else h+=`<p class="teams-sub">Sign in (Telegram or email) to make teams.</p>`;
    card.innerHTML=h;return;
  }
  const lu=t.lineup&&t.lineup.available?t.lineup:null;
  _tgSwipes(!(lu&&canEdit&&lu.kind==="pitch"));
  if(lu)h+=_lineupHtml(lu,canEdit);
  else h+=`<div class="teams-grid">`+t.teams.map(team=>`<div class="team-col"><div class="team-name">${team.emoji} Team ${esc(team.label)} <span class="team-n">${team.players.length}</span></div>`+
    (team.players.length?team.players.map((p,i)=>`<div class="team-player"><span class="team-pname"><span class="team-pnum">${i+1}.</span> ${esc(p.name)}</span>`+
      (canEdit?`<select class="team-move" aria-label="Move or swap ${esc(p.name)}" data-on-change="teamsMove" data-args="${rcArgs(p.key,RC_VALUE)}">`+
        `<optgroup label="Move to">`+t.teams.map(o=>`<option value="t${o.no}"${o.no===team.no?" selected":""}>${esc(o.label)}</option>`).join("")+`</optgroup>`+
        t.teams.filter(o=>o.no!==team.no&&o.players.length).map(o=>`<optgroup label="Swap with (Team ${esc(o.label)})">`+
          o.players.map(q=>`<option value="s${esc(q.key)}">⇄ ${esc(q.name)}</option>`).join("")+`</optgroup>`).join("")+
        `</select>`:"")+`</div>`).join("")
      :`<div class="teams-sub">—</div>`)+`</div>`).join("")+`</div>`;
  const acts=[];
  if(canEdit){
    acts.push(`<button class="btn btn-secondary teams-btn" data-on-click="teamsReshuffle">🔀 Reshuffle</button>`);
    const n=t.count%4+1<2?2:t.count%4+1;
    acts.push(formBtn(`🔢 Make ${n} teams`,n));
  }
  if(lu&&canEdit&&lu.kind==="pitch"){
    acts.push(`<button class="btn btn-secondary teams-btn" data-on-click="lineupFill">⤵ Fill empty spots</button>`);
  }
  if(lu&&canEdit)acts.push(`<button class="btn btn-secondary teams-btn" data-on-click="lineupClear">${lu.kind==="roles"?"Clear roles":"All to subs"}</button>`);
  if(lu)acts.push(`<button class="btn btn-secondary teams-btn" data-on-click="lineupCopy">📋 Copy text</button>`);
  if(_idToken&&_isWebAdmin){
    if(lu)acts.push(`<select id="lu-post-as" class="lu-post-as" aria-label="Post as"><option value="picture">🖼 Picture</option><option value="text">📝 Text</option></select>`);
    acts.push(`<button class="btn btn-secondary teams-btn" data-on-click="teamsPublish">📣 Publish</button>`);
    acts.push(t.locked?`<button class="btn btn-secondary teams-btn" data-on-click="teamsUnlock">🔓 Unlock</button>`
                      :`<button class="btn btn-secondary teams-btn" data-on-click="teamsLock">🔒 Lock</button>`);
  }
  if(acts.length)h+=`<div class="teams-actions">${acts.join("")}</div>`;
  h+=_teamVersionsHtml(t,canEdit);
  if(!_idToken)h+=`<p class="teams-sub">Sign in (Telegram or email) to move players.</p>`;
  else if(canEdit&&lu&&lu.kind==="roles")h+=`<p class="teams-sub">Pick a role for each player; use 🔀 Reshuffle or the team sheet in Telegram to change teams.</p>`;
  else if(canEdit&&lu)h+=`<p class="teams-sub">Drag a player onto a spot, or tap a player and then a spot. Drop on someone to swap; drop on Subs to bench them.</p>`;
  else if(canEdit)h+=`<p class="teams-sub">Use the menu next to a name to swap that player with someone, or move them.</p>`;
  card.innerHTML=h;
}

// Published versions (services/teams.py): each Publish is saved; anyone who
// may edit restores one while unlocked — the undo for a mistaken reshuffle.
let _tvOpen=false;
function _teamVersionsHtml(t,canEdit){
  const vs=t.versions||[];
  if(!vs.length)return"";
  let h=`<details class="team-versions"${_tvOpen?" open":""}><summary data-on-click="teamVersionsToggle">🕘 Published versions (${vs.length})</summary>`;
  h+=vs.map(v=>`<div class="team-version"><div><strong>v${v.no}</strong> · ${esc(v.by)} · ${esc(v.ago)} · ${esc(v.sizes)}`+
    `<div class="teams-sub">${v.changes.length?"Restoring: "+esc(v.changes.slice(0,6).join(", "))+(v.changes.length>6?` +${v.changes.length-6} more`:""):"Same as now"}</div></div>`+
    (canEdit&&v.changes.length?`<button class="btn btn-secondary teams-btn" data-on-click="teamsRestore" data-args="${rcArgs(v.no)}">↩ Restore</button>`:"")+`</div>`).join("");
  if(_idToken&&_isWebAdmin)h+=`<button class="btn btn-secondary teams-btn" data-on-click="teamsClearVersions">🗑 Clear saved versions</button>`;
  if(t.locked)h+=`<p class="teams-sub">Unlock the teams to restore a version.</p>`;
  // Same list as Telegram's 🕘 Versions screen (services/teams.recent_changes).
  const cl=t.changes_log||[];
  if(cl.length)h+=`<div class="teams-sub"><strong>📝 Last changes</strong>`+
    cl.map(c=>`<div>• ${esc(c.by)} ${esc(c.text)}${c.ago?" · "+esc(c.ago):""}</div>`).join("")+`</div>`;
  return h+`</details>`;
}
// A click on <summary> runs before the browser flips `open`: remember the
// state it is about to take, so a redraw (every change redraws) keeps it.
window.teamVersionsToggle=function(){const d=document.querySelector(".team-versions");_tvOpen=!(d&&d.open);};
window.teamsRestore=function(no){_teamsAction({action:"restore",version:Number(no)});};
window.teamsClearVersions=async function(){
  if(!await _confirmAction("Delete every saved version of these teams? This can't be undone."))return;
  _teamsAction({action:"clear_versions"});
};

// ── Lineup (services/lineup.py) — the two teams on a pitch. A player is
// placed by dragging (pointer events: mouse and touch) or by tapping them,
// then a spot. Every change is one server call and the reply redraws the
// card, so the page, Telegram and the API never disagree.
const _LU_LINES=`<svg class="lu-lines" viewBox="0 0 68 100" preserveAspectRatio="none" aria-hidden="true">`+
  `<rect x="2" y="2" width="64" height="96"/><line x1="2" y1="50" x2="66" y2="50"/><circle cx="34" cy="50" r="8"/>`+
  `<rect x="16" y="2" width="36" height="14"/><rect x="25" y="2" width="18" height="5"/>`+
  `<rect x="16" y="84" width="36" height="14"/><rect x="25" y="93" width="18" height="5"/></svg>`;
// A half-pitch (3–4 teams): goal at the bottom, halfway line at the top.
const _LU_HALF=`<svg class="lu-lines" viewBox="0 0 68 62" preserveAspectRatio="none" aria-hidden="true">`+
  `<rect x="2" y="2" width="64" height="58"/><path d="M24 2a10 10 0 0 0 20 0"/>`+
  `<rect x="16" y="46" width="36" height="14"/><rect x="25" y="55" width="18" height="5"/></svg>`;
// Basketball (services/lineup._draw_court): a basket at each end / the bottom.
const _LU_COURT=`<svg class="lu-lines lu-court-lines" viewBox="0 0 68 100" preserveAspectRatio="none" aria-hidden="true">`+
  `<rect x="2" y="2" width="64" height="96"/><line x1="2" y1="50" x2="66" y2="50"/><circle cx="34" cy="50" r="8"/>`+
  `<rect class="paint" x="23" y="2" width="22" height="18"/><rect class="paint" x="23" y="80" width="22" height="18"/>`+
  `<path d="M5.4 2v6a28.6 28.6 0 0 0 57.2 0V2"/><path d="M5.4 98v-6a28.6 28.6 0 0 1 57.2 0v6"/>`+
  `<circle class="hoop" cx="34" cy="6.8" r="2.4"/><circle class="hoop" cx="34" cy="93.2" r="2.4"/></svg>`;
const _LU_COURT_HALF=`<svg class="lu-lines lu-court-lines" viewBox="0 0 68 62" preserveAspectRatio="none" aria-hidden="true">`+
  `<rect x="2" y="2" width="64" height="58"/><path d="M24 2a10 10 0 0 0 20 0"/>`+
  `<rect class="paint" x="23" y="36" width="22" height="24"/>`+
  `<path d="M5.4 60v-6a28.6 28.6 0 0 1 57.2 0v6"/><circle class="hoop" cx="34" cy="54" r="2.4"/></svg>`;
// Same numbers as services/lineup.pitch_xy, so the page matches the picture.
function _lineupXY(ti,pos,formation,board){
  const lines=[1].concat(String(formation).split("-").map(Number));
  const [li,i]=String(pos).split(":").map(Number);
  if(board){
    const by=lines.length===4?[84,61,38,15]:[84,52,20];
    return [(i+1)/(lines[li]+1)*100,by[li]];
  }
  const ys=lines.length===4?[91,79.5,68,56.5]:[91,75,59];
  return [(i+1)/(lines[li]+1)*100,ti===0?ys[li]:100-ys[li]];
}
function _luInitials(n){return String(n||"?").trim().slice(0,2).toUpperCase();}
let _luSel=null;            // {key, team} — a tapped player waiting for a spot
let _luDrag=null, _luSuppress=false;

// Cricket: no pitch — each player gets a role (WK/BAT/AR/BOWL) from a menu.
function _rolesHtml(lu,canEdit){
  const opts=sel=>`<option value=""${sel?"":" selected"}>No role</option>`+
    lu.roles.map(r=>`<option value="${esc(r.code)}"${sel===r.code?" selected":""}>${esc(r.emoji+" "+r.label)}</option>`).join("");
  // 🧤 beside the wicket-keeper's name, so the keeper stands out in the list.
  // Name on its own line, role menu under it: side by side, the menu's
  // "🧤 Wicket-keeper" took the whole row on a phone and the name vanished.
  const row=(p,role,tm)=>`<div class="team-player role-row"><span class="team-pname">${role==="WK"?'<span class="wk-mark" title="Wicket-keeper">🧤</span> ':""}${esc(_luDisp(tm,p.key,p.name))}</span>`+
    (canEdit?`<select class="team-move" aria-label="Role for ${esc(p.name)}" data-on-change="lineupRole" data-args="${rcArgs(p.key,tm.no,RC_VALUE)}">${opts(role)}</select>`
            :`<span class="teams-sub">${esc(role||"—")}</span>`)+`</div>`;
  // Batting order: numbered, ↑/↓ to move one place (services/lineup.move_batter).
  const batting=tm=>(tm.batting&&tm.batting.length)?`<div class="bat-order"><div class="bat-hdr">🏏 Batting order</div>`+
    tm.batting.map((b,i)=>`<div class="bat-row"><span class="bat-nm"><span class="bat-no">${i+1}.</span> ${esc(_luDisp(tm,b.key,b.name))}</span>`+
      (canEdit?`<span class="bat-btns"><button type="button" class="btn btn-secondary bat-mv" data-on-click="lineupBat" data-args="${rcArgs(tm.no,b.key,"up")}"${i===0?" disabled":""} aria-label="Move ${esc(b.name)} up">↑</button>`+
               `<button type="button" class="btn btn-secondary bat-mv" data-on-click="lineupBat" data-args="${rcArgs(tm.no,b.key,"down")}"${i===tm.batting.length-1?" disabled":""} aria-label="Move ${esc(b.name)} down">↓</button></span>`:"")+
      `</div>`).join("")+`</div>`:"";
  return `<div class="teams-grid">`+lu.teams.map(tm=>`<div class="team-col"><div class="team-name">${tm.emoji} Team ${esc(tm.label)} <span class="team-n">${tm.slots.length+tm.subs.length}</span></div>`+
    tm.slots.map(sl=>row(sl,sl.role,tm)).join("")+tm.subs.map(p=>row(p,"",tm)).join("")+_captainsHtml(tm,canEdit)+batting(tm)+`</div>`).join("")+`</div>`+
    `<p class="teams-sub">🧤 WK wicket-keeper · 🏏 BAT batter · ⭐ AR all-rounder · 🎯 BOWL bowler</p>`;
}
window.lineupBat=function(team,key,dir){_teamsAction({action:"lineup_bat",team_no:Number(team),who_key:key,position:dir});};

// Captain / vice-captain, any sport: "Ravi (C)", "Amit (VC)" on every sheet.
function _luMembers(tm){return tm.slots.filter(s=>s.key).map(s=>({key:s.key,name:s.name})).concat(tm.subs||[]);}
function _luDisp(tm,key,name){
  if(key&&key===tm.captain)return `${name} (C)`;
  if(key&&key===tm.vice_captain)return `${name} (VC)`;
  return name;
}
function _captainsHtml(tm,canEdit){
  const ms=_luMembers(tm);
  const nameOf=k=>(ms.find(m=>m.key===k)||{}).name;
  if(!canEdit){
    const bits=[tm.captain?`C: ${esc(nameOf(tm.captain)||"")}`:"",tm.vice_captain?`VC: ${esc(nameOf(tm.vice_captain)||"")}`:""].filter(Boolean);
    return bits.length?`<div class="teams-sub cap-line">${bits.join(" · ")}</div>`:"";
  }
  const pick=(role,cur)=>`<label class="cap-pick">${role==="C"?"Captain":"Vice-captain"} <select data-on-change="lineupCaptain" data-args="${rcArgs(tm.no,role,RC_VALUE)}" aria-label="Team ${esc(tm.label)} ${role==="C"?"captain":"vice-captain"}">`+
    `<option value=""${cur?"":" selected"}>—</option>`+ms.map(m=>`<option value="${esc(m.key)}"${m.key===cur?" selected":""}>${esc(m.name)}</option>`).join("")+`</select></label>`;
  return `<div class="cap-row">${pick("C",tm.captain)}${pick("VC",tm.vice_captain)}</div>`;
}
window.lineupCaptain=function(team,role,key){_teamsAction({action:"lineup_captain",team_no:Number(team),position:role,who_key:key||""});};
window.lineupRole=function(key,team,role){_teamsAction({action:"lineup_place",who_key:key,team_no:Number(team),position:role||""});};

function _lineupHtml(lu,canEdit){
  if(lu.kind==="roles")return _rolesHtml(lu,canEdit);
  const drag=canEdit?" lu-drag":"";
  let h="";
  if(lu.court){
    h+=`<p class="teams-sub">5-a-side · PG, SG, SF, PF and C</p>`;
  }else if(canEdit){
    h+=`<div class="lu-controls"><span class="lu-step" role="group" aria-label="Players per side">`+
      `<button type="button" class="btn btn-secondary" data-on-click="lineupSide" data-args="${rcArgs(lu.side-1)}"${lu.side<=(lu.side_min||4)?" disabled":""} aria-label="Fewer per side">−</button>`+
      `<b>${lu.side}-a-side</b>`+
      `<button type="button" class="btn btn-secondary" data-on-click="lineupSide" data-args="${rcArgs(lu.side+1)}"${lu.side>=(lu.side_max||11)?" disabled":""} aria-label="More per side">+</button></span>`+
      lu.teams.map(tm=>`<label class="lu-form"><span class="lu-dot lu-t${tm.no}"></span>${esc(tm.label)} `+
        `<select data-on-change="lineupFormation" data-args="${rcArgs(tm.no,RC_VALUE)}" aria-label="Team ${esc(tm.label)} formation">`+
        lu.options.map(f=>`<option value="${esc(f)}"${f===tm.formation?" selected":""}>${esc(f)}</option>`).join("")+`</select></label>`).join("")+
      `</div>`;
  }else{
    h+=`<p class="teams-sub">${lu.side}-a-side · ${lu.teams.map(tm=>`Team ${esc(tm.label)} ${esc(tm.formation)}`).join(lu.layout==="boards"?" · ":" vs ")}</p>`;
  }
  const board=lu.layout==="boards";
  const slotHtml=(tm,ti,sl)=>{
    const [x,y]=_lineupXY(ti,sl.pos,tm.formation,board);
    const sel=_luSel&&sl.key&&_luSel.key===sl.key?" lu-sel":"";
    const target=_luSel&&!sl.key?" lu-target":"";
    const gk=sl.key&&sl.role==="GK"?" lu-gk":"";   // gold ring + GK tag, as in the picture
    return `<button type="button" class="lu-slot lu-t${tm.no}${sl.key?" lu-filled"+drag:""}${gk}${sel}${target}" style="left:${x.toFixed(2)}%;top:${y.toFixed(2)}%"`+
      ` data-lu-team="${tm.no}" data-lu-pos="${esc(sl.pos)}"${sl.key?` data-lu-key="${esc(sl.key)}"`:""}`+
      (canEdit?` data-on-click="lineupTapSlot" data-args="${rcArgs(tm.no,sl.pos,sl.key||"")}"`:"")+
      ` aria-label="Team ${esc(tm.label)} ${esc(sl.role)}: ${sl.name?esc(sl.name):"empty"}">`+
      `<span class="lu-disc">${sl.key?esc(_luInitials(sl.name)):esc(sl.role)}</span>${sl.name?`<span class="lu-nm">${esc(_luDisp(tm,sl.key,sl.name))}</span>`:""}</button>`;
  };
  const subsHtml=tm=>`<div class="lu-subrow lu-t${tm.no}" data-lu-team="${tm.no}" data-lu-subs="1"${canEdit?` data-on-click="lineupTapSubs" data-args="${rcArgs(tm.no)}"`:""}>`+
    `<span class="lu-sublbl"><span class="lu-dot lu-t${tm.no}"></span>Subs ${esc(tm.label)}</span>`+
    (tm.subs.length?tm.subs.map(p=>`<button type="button" class="lu-chip${drag}${_luSel&&_luSel.key===p.key?" lu-sel":""}" data-lu-key="${esc(p.key)}" data-lu-team="${tm.no}"`+
      (canEdit?` data-on-click="lineupTapChip" data-args="${rcArgs(p.key,tm.no,RC_EVENT)}"`:"")+`>${esc(_luDisp(tm,p.key,p.name))}</button>`).join("")
      :`<span class="teams-sub">none</span>`)+`</div>`;
  if(board){
    // 3–4 teams: each team's formation on its own half-pitch, attacking up.
    // How the teams play is the admin's call — nothing here assumes a rotation.
    h+=`<div class="lu-boards lu-n${lu.teams.length}">`+lu.teams.map((tm,ti)=>
      `<div class="lu-board lu-t${tm.no}"><div class="lu-bhead"><span class="lu-btag">Team ${esc(tm.label)} · ${tm.slots.filter(sl=>sl.key).length+tm.subs.length}</span>`+
      `<span class="teams-sub">${lu.court?"":esc(tm.formation)}</span></div>`+
      `<div class="lu-pitch lu-half${lu.court?" lu-court":""}" role="group" aria-label="Team ${esc(tm.label)} ${lu.court?"court":"pitch"}">${lu.court?_LU_COURT_HALF:_LU_HALF}`+
      tm.slots.map(sl=>slotHtml(tm,ti,sl)).join("")+`</div>${subsHtml(tm)}${_captainsHtml(tm,canEdit)}</div>`).join("")+`</div>`;
    return h;
  }
  h+=`<div class="lu-pitch${lu.court?" lu-court":""}" role="group" aria-label="${lu.court?"Court":"Pitch"}">${lu.court?_LU_COURT:_LU_LINES}`;
  lu.teams.forEach((tm,ti)=>{
    h+=`<span class="lu-tag lu-tag${ti} lu-t${tm.no}">Team ${esc(tm.label)}</span>`;
    tm.slots.forEach(sl=>{h+=slotHtml(tm,ti,sl);});
  });
  h+=`</div><div class="lu-subs">`+lu.teams.map(subsHtml).join("")+`</div>`;
  h+=`<div class="lu-caps">`+lu.teams.map(tm=>{const c=_captainsHtml(tm,canEdit);return c?`<div class="lu-cap lu-t${tm.no}"><span class="lu-cap-h"><span class="lu-dot lu-t${tm.no}"></span>Team ${esc(tm.label)}</span>${c}</div>`:"";}).join("")+`</div>`;
  return h;
}

function _luRedraw(){if(activeRcData)renderTeams(activeRcData);}
// Inside Telegram, dragging a player down the pitch was read as Telegram's
// swipe-down-to-minimise; coming back then reloaded the page mid-lineup.
// Off only while a draggable pitch is on screen (Bot API 7.7+).
let _tgSwipesOn=true;
function _tgSwipes(on){
  if(on===_tgSwipesOn||!tg||!_inTelegramApp())return;
  try{
    if(tg.isVersionAtLeast&&!tg.isVersionAtLeast("7.7"))return;
    if(on)tg.enableVerticalSwipes&&tg.enableVerticalSwipes();
    else tg.disableVerticalSwipes&&tg.disableVerticalSwipes();
    _tgSwipesOn=on;
  }catch(e){}
}
function _luPlace(key,team,pos){
  _luSel=null;
  _teamsAction({action:"lineup_place",who_key:key,team_no:Number(team),position:pos||""});
}
window.lineupSide=function(n){_luSel=null;_teamsAction({action:"lineup_side",side:Number(n)});};
window.lineupFormation=function(no,f){_luSel=null;_teamsAction({action:"lineup_formation",team_no:Number(no),formation:String(f)});};
window.lineupFill=function(){_luSel=null;_teamsAction({action:"lineup_fill"});};
window.lineupClear=function(){_luSel=null;_teamsAction({action:"lineup_clear"});};
window.lineupTapSlot=function(team,pos,key){
  if(_luSuppress)return;
  if(_luSel){
    if(_luSel.key===key){_luSel=null;_luRedraw();return;}
    _luPlace(_luSel.key,team,pos);return;
  }
  if(key){_luSel={key,team:Number(team)};_luRedraw();}
  else toast("Tap a player first, then the spot.",2200);
};
window.lineupTapChip=function(key,team,ev){
  if(ev&&ev.stopPropagation)ev.stopPropagation();   // not also "drop on Subs"
  if(_luSuppress)return;
  _luSel=_luSel&&_luSel.key===key?null:{key,team:Number(team)};
  _luRedraw();
};
window.lineupTapSubs=function(team){
  if(_luSuppress||!_luSel)return;
  _luPlace(_luSel.key,team,"");
};
window.lineupCopy=function(){
  const lu=activeRcData&&activeRcData.teams&&activeRcData.teams.lineup;
  if(!lu||!lu.text)return;
  if(navigator.clipboard&&navigator.clipboard.writeText){
    navigator.clipboard.writeText(lu.text).then(()=>toast("Copied — paste it into any chat or forum.",2400),
      ()=>toast("Couldn't copy here — use /lineup in the group.",3000));
  }else toast("Couldn't copy here — use /lineup in the group.",3000);
};

// Drag: one set of listeners for the page; only elements marked .lu-drag
// (drawn only while the teams can be edited) start a drag.
function _luDropTarget(x,y){
  const el=document.elementFromPoint(x,y);
  return el&&(el.closest("[data-lu-pos]")||el.closest("[data-lu-subs]"));
}
document.addEventListener("pointerdown",e=>{
  const src=e.target.closest&&e.target.closest(".lu-drag");
  if(!src||!_idToken)return;
  _luDrag={key:src.dataset.luKey,x:e.clientX,y:e.clientY,moved:false,ghost:null,
    name:(src.querySelector(".lu-nm")||src).textContent};
});
document.addEventListener("pointermove",e=>{
  if(!_luDrag)return;
  if(!_luDrag.moved&&Math.hypot(e.clientX-_luDrag.x,e.clientY-_luDrag.y)<6)return;
  if(!_luDrag.moved){
    _luDrag.moved=true;
    const g=document.createElement("div");g.className="lu-ghost";g.textContent=_luDrag.name;
    document.body.appendChild(g);_luDrag.ghost=g;
  }
  e.preventDefault();
  _luDrag.ghost.style.left=e.clientX+"px";_luDrag.ghost.style.top=e.clientY+"px";
  document.querySelectorAll(".lu-over").forEach(n=>n.classList.remove("lu-over"));
  const t=_luDropTarget(e.clientX,e.clientY);
  if(t)t.classList.add("lu-over");
},{passive:false});
function _luEndDrag(e,drop){
  const d=_luDrag;_luDrag=null;
  document.querySelectorAll(".lu-over").forEach(n=>n.classList.remove("lu-over"));
  if(!d||!d.moved)return;
  if(d.ghost)d.ghost.remove();
  _luSuppress=true;setTimeout(()=>{_luSuppress=false;},0);   // the click that follows a drop
  if(!drop)return;
  const t=_luDropTarget(e.clientX,e.clientY);
  if(!t)return;
  if(t.dataset.luPos){
    if(t.dataset.luKey===d.key)return;                // dropped where it started
    _luPlace(d.key,t.dataset.luTeam,t.dataset.luPos);
  }else _luPlace(d.key,t.dataset.luTeam,"");
}
document.addEventListener("pointerup",e=>_luEndDrag(e,true));
document.addEventListener("pointercancel",e=>_luEndDrag(e,false));

async function _teamsAction(body){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);return;}
  const rc=activeRcData;
  if(!rc)return;
  _teamsTouchedAt=Date.now();   // only a change actually sent pauses the sync
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/rollcalls/${encodeURIComponent(rc.rollcall_id)}/teams`,{
      method:"POST",headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
      body:JSON.stringify(body),signal:AbortSignal.timeout(10000),
    });
    const d=await res.json().catch(()=>({}));
    if(!res.ok)throw new Error(typeof d.detail==="string"?d.detail:"Could not update teams");
    const msg=d.message;delete d.message;
    // Store on the rollcall it was made for — never on whichever tab is
    // showing when the reply lands (several rollcalls can be open).
    (groupData&&groupData.rollcalls||[]).forEach(r=>{if(r.rollcall_id===rc.rollcall_id)r.teams=d;});
    if(activeRcData&&activeRcData.rollcall_id===rc.rollcall_id){activeRcData.teams=d;renderTeams(activeRcData);}
    if(msg)toast(msg,2200);
  }catch(e){toast(e.message||"Could not update teams",3500);if(activeRcData)renderTeams(activeRcData);}
}
window.teamsForm=function(n){_teamsAction({action:"form",count:Number(n)});};
window.teamsReshuffle=function(){_teamsAction({action:"reshuffle"});};
// The player dropdown's value is "t<team no>" (move) or "s<player key>" (swap).
window.teamsMove=function(key,choice){
  choice=String(choice||"");
  if(choice[0]==="s")_teamsAction({action:"swap",who_key:key,with_key:choice.slice(1)});
  else _teamsAction({action:"move",who_key:key,team_no:Number(choice.slice(1))});
};
window.teamsLock=function(){_teamsAction({action:"lock"});};
window.teamsUnlock=function(){_teamsAction({action:"unlock"});};
window.teamsPublish=function(){
  const as=document.getElementById("lu-post-as");
  _teamsAction(as?{action:"publish",post_as:as.value}:{action:"publish"});
};

// Admin-only per-row controls (move to another list / remove) — web parity
// for the admin console's Rollcalls-tab actions. "waiting" has no manual
// move target (it's a computed overflow list, same as the admin console).
// Rows carry the member's exact key (Telegram id, or "is a proxy" + its
// name): the display label alone can't address "Ravi (@ravi)" or tell two
// username-less namesakes apart.
function _rowAdminActs(u,statusKey){
  const moveOpts=["in","out","maybe"].filter(s=>s!==statusKey)
    .map(s=>`<option value="${s}">${s.toUpperCase()}</option>`).join("");
  return `<span class="li-admin-acts" data-name="${esc(u.name)}" data-uid="${u.user_id==null?"":esc(String(u.user_id))}" data-proxy="${u.is_proxy?"1":""}">
    <select class="li-move-sel" title="Move to another list">
      <option value="">Move→</option>${moveOpts}
    </select>
    <button type="button" class="li-remove-btn" title="Remove">✕</button>
  </span>`;
}

function _wireRowAdminActs(){
  document.querySelectorAll("#lists-container .li-admin-acts").forEach(el=>{
    const name=el.dataset.name;
    const who={user_id:el.dataset.uid?Number(el.dataset.uid):null,is_proxy:!!el.dataset.proxy};
    const sel=el.querySelector(".li-move-sel");
    const delBtn=el.querySelector(".li-remove-btn");
    sel.addEventListener("change",()=>{
      if(!sel.value)return;
      doMoveUser(name,sel.value,who);
      sel.value="";
    });
    delBtn.addEventListener("click",async()=>{
      if(!await _confirmAction(`Remove ${name} from this rollcall?`))return;
      doRemoveUser(name,who);
    });
  });
}

window.doMoveUser=async function(name,newStatus,who){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);return;}
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/rollcalls/move-user`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,rollcall_num:activeTabIdx+1,rollcall_id:activeRcData?.rollcall_id,name,new_status:newStatus,...(who||{})}),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"Failed to move");}
    _rollcallChanged(await res.json());
    toast(`Moved ${name} to ${newStatus.toUpperCase()}`,2200);
  }catch(e){
    toast(e.message||"Could not move user",3500);
  }
};

window.doRemoveUser=async function(name,who){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);return;}
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/rollcalls/remove-user`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,rollcall_num:activeTabIdx+1,rollcall_id:activeRcData?.rollcall_id,name,...(who||{})}),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"Failed to remove");}
    _rollcallChanged(await res.json());
    toast(`Removed ${name}`,2200);
  }catch(e){
    toast(e.message||"Could not remove user",3500);
  }
};

function renderLists(){
  if(!activeRcData)return;
  const{in:inL,out:outL,maybe:maybeL,waiting:waitL}=activeRcData;
  function section(label,cls,items,statusKey){
    const rows=items.length?items.map((u,i)=>{
      const isYou=currentName&&_isMyEntry(u);
      const av=`<span class="av" style="background:${avColor(u.name)}">${esc((u.name[0]||"?").toUpperCase())}</span>`;
      // The comment sits UNDER the name, never beside it: side by side, a long
      // one (up to 100 chars) kept its share of the row while the name was
      // squeezed to "…" — on a phone with the admin controls, to nothing.
      const cm=u.comment?`<span class="li-comment" title="${esc(u.comment)}">${esc(u.comment)}</span>`:"";
      const tgDot=u.is_proxy===false?'<span class="tg-dot" title="Telegram user"></span>'
        :u.is_proxy?'<span class="guest-tag" title="Added by an admin — not on Telegram">guest</span>':"";
      const adminActs=(_isWebAdmin&&statusKey!=="waiting")?_rowAdminActs(u,statusKey):"";
      return `<li class="${isYou?"you":""}">
        <span class="li-pos">${i+1}</span>${av}
        <span class="li-main"><span class="li-name">${esc(u.name)}${tgDot}</span>${cm}</span>
        ${adminActs}
      </li>`;
    }).join(""):"";
    return`<div class="list-sect">
      <div class="list-lbl ${cls}">${label}<span class="list-cnt">(${items.length})</span></div>
      ${items.length?`<ul class="list-items">${rows}</ul>`:'<p class="empty" style="margin:0;padding:2px 0">—</p>'}
    </div>`;
  }
  const html=section("IN","in",inL,"in")+section("OUT","out",outL,"out")+section("MAYBE","maybe",maybeL,"maybe")+(waitL.length?section("WAIT","wait",waitL,"waiting"):"");
  $("lists-container").innerHTML=html||'<p class="empty">No votes yet.</p>';
  if(_isWebAdmin)_wireRowAdminActs();
}

// ── Tabs ───────────────────────────────────────────────────────────────────
function renderTabs(rcs){
  $("tab-bar").innerHTML="";
  rcs.forEach((rc,idx)=>{
    const btn=document.createElement("button");
    btn.className="tab-btn"+(idx===activeTabIdx?" active":"");
    btn.innerHTML=`<span class="tn">#${idx+1}</span><span class="tt">${esc(rc.title)}</span>`;
    btn.addEventListener("click",()=>switchTab(idx));
    $("tab-bar").appendChild(btn);
  });
}
function switchTab(idx){
  activeTabIdx=idx;
  if(!groupData)return;
  renderTabs(groupData.rollcalls);
  renderRollcall(groupData.rollcalls[idx]);
}

// ── Load ───────────────────────────────────────────────────────────────────
// Too many people opening the page at once from one address (the panel just
// went up) gets a 429: wait what the server says and try again, a few times,
// instead of showing "Rate limit: 60 requests / 60s" as if the link were bad.
function _busyError(res){
  const e=new Error("busy");e.busy=true;e.retryAfter=Number(res.headers.get("Retry-After"))||5;return e;
}
function _loadingText(t){const p=document.querySelector("#loading p");if(p)p.textContent=t;}
async function load(attempt){
  attempt=attempt||0;
  // Mini App auth fires in parallel with page data; errors are silent
  if(tg&&tg.initData&&!attempt)_miniappAuth().catch(()=>{});
  try{IS_GROUP?await loadGroup():await loadJoin();}
  catch(e){
    if(e.busy&&attempt<4){
      const s=Math.min(Math.max(e.retryAfter,2),30);
      _loadingText(`Lots of people are opening this right now — trying again in ${s}s…`);
      setTimeout(()=>load(attempt+1),s*1000);return;
    }
    showError(e.busy?"Lots of people are opening this right now. Tap Retry in a moment."
      :(e.message||"Could not connect. Check your internet and tap Retry."));return;}
  _loadingText("Loading…");
  $("loading").classList.add("hidden");
  $("main").classList.remove("hidden");
  renderIdentity();scheduleRefresh();
  _finishArrival();
  if(IS_GROUP){fetchPresence();_checkWebAdmin().catch(()=>{});}
}

async function loadJoin(){
  const res=await fetch("/api/v1/web/"+URL_TOKEN);
  if(res.status===429)throw _busyError(res);
  if(!res.ok){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"This link is invalid or has ended.");}
  $("tab-card").classList.add("hidden");
  renderRollcall(await res.json());
}

// ── Upcoming scheduled rollcalls ───────────────────────────────────────────
// The server says when each one opens next (services/templates.next_open):
// the scheduler's own rule in the GROUP's timezone. Working it out here used
// the visitor's timezone, guessed at "every 2 weeks", and dropped daily and
// monthly schedules altogether.
function _upcomingEffectiveDate(u){
  const at=u.next_open_at||u.scheduled_at;
  if(!at)return null;
  const d=new Date(at);
  return isNaN(d)?null:d;
}
function renderUpcoming(upcoming){
  const el=$("upcoming-card");
  if(!el)return;
  const thisWeek=(upcoming||[]).filter(u=>{
    const d=_upcomingEffectiveDate(u);
    return d&&(d-new Date())<=7*24*60*60*1000;
  }).sort((a,b)=>{
    const da=_upcomingEffectiveDate(a);
    const db=_upcomingEffectiveDate(b);
    return (da||0)-(db||0);
  });
  if(!thisWeek.length){el.classList.add("hidden");return;}
  el.classList.remove("hidden");
  // Two distinct things were previously shown as one unlabeled date/time:
  // schedule_day/time is when the rollcall AUTO-OPENS (recurring); event_
  // day/time is when the game itself happens (Event Details). Label both
  // explicitly instead of only showing the open time and calling it done.
  el.innerHTML=`<div class="upcoming-header">📅 Upcoming Rollcalls</div>`
    +thisWeek.map(u=>{
      const d=_upcomingEffectiveDate(u);
      const dateStr=d?d.toLocaleDateString(undefined,{weekday:"short",month:"short",day:"numeric"}):"";
      const timeStr=d?d.toLocaleTimeString(undefined,{hour:"2-digit",minute:"2-digit"}):"";
      const title=u.title||u.name;
      const isOnce=!!u.scheduled_at;
      const hasEvent=u.event_day&&u.event_time;
      const eventStr=hasEvent
        ?`🏟 Event: ${esc(u.event_day[0].toUpperCase()+u.event_day.slice(1))} ${esc(u.event_time)}`
        :"";
      const meta=[u.location?`📍 ${esc(u.location)}`:"",u.fee?`💰 ${esc(u.fee)}`:"",u.limit?`👥 Cap: ${esc(u.limit)}`:""].filter(Boolean).join(" · ");
      return `<div class="upcoming-row">
        <div class="upcoming-when" title="Opens (auto-starts)"><span class="upcoming-day">${dateStr}</span><span class="upcoming-time">${timeStr}</span></div>
        <div class="upcoming-info">
          <div class="upcoming-title">${esc(title)}</div>
          <div class="upcoming-opens-lbl">${isOnce?"Opens for voting (one-time)":"Opens for voting"}</div>
          ${eventStr?`<div class="upcoming-event">${eventStr}</div>`:""}
          ${meta?`<div class="upcoming-meta">${meta}</div>`:""}
        </div>
      </div>`;
    }).join("");
}
async function loadGroup(){
  const asked=Date.now();
  const res=await fetch(API_GROUP);
  if(res.status===429)throw _busyError(res);
  if(!res.ok){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"This group link is invalid.");}
  const d=await res.json();
  // Your own vote was answered while this was on its way: this copy is older.
  if(groupData&&_changedAt>=asked)return loadGroup();
  _adoptGroupData(d);
  renderGroup();
}

// Everything loadGroup() does once the data is in hand. Split out so the
// page can be re-rendered from a known groupData without a round trip —
// which is also the only way a headless check can exercise states the
// fixtures don't happen to produce, like "no rollcall running".
function renderGroup(){
  if(!groupData)return;
  const rcs=groupData.rollcalls||[];
  // Persist this group in recents + update page title
  const gname=groupData.group_name||"RollCall Group";
  _saveGroup(URL_TOKEN,gname);
  if(gname)document.title=`RollCall — ${gname}`;
  renderUpcoming(groupData.upcoming||[]);
  if(!rcs.length){
    ["rc-title","rc-meta","count-badge"].forEach(id=>{$(id)&&($(id).textContent="")});
    $("tab-card").classList.add("hidden");
    // The rollcall header card is part of the "there is a game" story; with
    // no game it was an empty bordered box above an empty column.
    $("rc-card")?.classList.add("hidden");
    $("no-rollcalls").classList.remove("hidden");
    ["identity-card","vote-card","lists-card","teams-card"].forEach(id=>$(id)?.classList.add("hidden"));
    activeRcData=null;_tgSwipes(true);
    // Nothing is counting down, so the refresh bar is a progress indicator
    // for no progress — and the identity strip asks "who's voting?" about a
    // vote that doesn't exist. The empty state carries the column alone.
    $("refresh-bar-wrap")?.classList.add("hidden");
    renderEmptyState();
    _syncAdminRcControls();
  }else if(rcs.length===1){$("tab-card").classList.add("hidden");renderRollcall(rcs[0]);}
  else{$("tab-card").classList.remove("hidden");if(activeTabIdx>=rcs.length)activeTabIdx=0;renderTabs(rcs);renderRollcall(rcs[activeTabIdx]);}
  _syncViewTabs();
  _syncActivityCard();
  loadWebStats();
  // Show bookmark card + share button in group mode
  const bc=document.getElementById("bookmark-card");
  if(bc)bc.classList.remove("hidden");
  const sb=document.getElementById("share-btn");
  if(sb&&navigator.share)sb.style.display="";
  renderGroupCta();
  _loadMembership();
}

// ── Membership (people the bot can't see) ─────────────────────────────────
// A Telegram member of a Telegram group is a member because Telegram says so;
// everyone else — no Telegram, or any web-only group — joins from this page.
function _membershipRelevant(){
  return IS_GROUP&&_idToken&&(_isLocalUid(_verifiedUserId)||(groupData&&groupData.web_only));
}
async function _loadMembership(force){
  if(!_membershipRelevant()){_membership=null;_renderMembership();return;}
  if(!force&&_membershipFor===_idToken){_renderMembership();return;}
  _membershipFor=_idToken;
  try{
    const r=await fetch(`${API_GROUP}/membership`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    _membership=r.ok?await r.json():null;
  }catch(_){_membership=null;}
  _renderMembership();
  renderAcctMenu();
}
function _renderMembership(){
  const el=document.getElementById("membership-card");
  if(!el)return;
  const m=_membership;
  if(!m||m.member||_isWebAdmin){el.classList.add("hidden");el.innerHTML="";return;}
  let title,sub,btn="";
  if(m.pending){
    title="⏳ Waiting for an admin to let you in";
    sub="You asked to join. Once an admin approves you, you can vote — you'll get a notification.";
  }else if(m.denied){
    title="This group's admins didn't approve your request";
    sub="Ask the person who shared the link if you think that's a mistake.";
  }else if(m.can_join){
    title="👋 You're not in this group yet";
    sub=m.needs_approval?"Ask to join — an admin approves new members, then you can vote."
                        :"Join to vote and get notified when a new game opens.";
    btn=`<button class="btn btn-primary" data-on-click="joinThisGroup">${m.needs_approval?"Ask to join":"Join group"}</button>`;
  }else{el.classList.add("hidden");return;}
  el.innerHTML=`<div class="mc-text"><div class="mc-title">${esc(title)}</div><div class="mc-sub">${esc(sub)}</div></div>${btn}`;
  el.classList.remove("hidden");
}
window.joinThisGroup=async function(){
  try{
    const r=await fetch(`${API_GROUP}/join`,{method:"POST",
      headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
      body:JSON.stringify(currentName?{name:currentName}:{}),signal:AbortSignal.timeout(8000)});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.detail||"Couldn't join");
    toast(d.pending?"🚪 Asked — an admin will approve you":d.denied?"The admins didn't approve your request":"✅ You're in",4000);
    _loadMembership(true);
    if(typeof loadWebStats==="function")loadWebStats();
  }catch(e){toast(e.message||"Couldn't join",4000);}
};
window.leaveThisGroup=async function(){
  const name=(groupData&&groupData.group_name)||"this group";
  if(!await _confirmAction(`Leave ${name}?\n\nYou stop getting its notifications and can't vote there. Your past games and money records stay in the group's history.`))return;
  try{
    const r=await fetch(`${API_GROUP}/leave`,{method:"POST",headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.detail||"Couldn't leave");}
    toast(`You left ${name}`,3500);
    _loadMembership(true);
  }catch(e){toast(e.message||"Couldn't leave",4500);}
};
// Invite: the share sheet where there is one, the clipboard otherwise.
window.inviteToGroup=function(){
  const url=window.location.origin+`/web/group/${URL_TOKEN}`;
  const name=(groupData&&groupData.group_name)||"our group";
  if(navigator.share){
    navigator.share({title:`Join ${name} on RollCall`,text:`Vote in/out for ${name}'s games here:`,url}).catch(()=>{});
  }else{copyGroupLink();}
};

// "Create your own group" footer — the viral loop for guests who arrived via
// a shared link. Deep-links to the bot with ?startgroup so Telegram prompts
// them to pick a group to add it to. Names and the username only — no tokens.
function renderGroupCta(){
  const u=groupData&&groupData.bot_username;
  const webFirst=(groupData&&groupData.web_only)||_isLocalUid(_verifiedUserId);
  if(!u&&!webFirst)return;
  let el=document.getElementById("group-cta");
  if(!el){
    el=document.createElement("div");
    el.id="group-cta";
    el.className="group-cta";
    // #main, not bookmark-card's parent: since the two-column layout landed
    // that parent is #col-side, which on desktop is a sticky sidebar — this
    // is a page footer and belongs across the bottom of both columns
    // (grid-column:1/-1 in the desktop block of style.css).
    const container=document.getElementById("main");
    if(!container)return;
    container.appendChild(el);
  }
  // Two ways to start one: on the web (no Telegram needed) or in Telegram.
  // Someone who came without Telegram sees the web way first.
  const web=`<a href="/web/?create=1">Create your own group →</a>`;
  const tg=u?`<a href="https://t.me/${esc(u)}?startgroup=true" target="_blank" rel="noopener">${webFirst?"or add it to Telegram":"Create your own group →"}</a>`:"";
  el.innerHTML=`⚡ Made with <strong>RollCall</strong><br>`+(webFirst?web+(tg?" "+tg:""):tg+` <a href="/web/?create=1">or start one on the web</a>`);
}

// ── Auto-refresh ───────────────────────────────────────────────────────────
let _refreshTimer=null;
function scheduleRefresh(){
  if(_refreshTimer)clearTimeout(_refreshTimer);
  const fill=$("refresh-fill");
  if(fill){fill.style.transition="none";fill.style.width="100%";requestAnimationFrame(()=>requestAnimationFrame(()=>{fill.style.transition="width 30s linear";fill.style.width="0%";}))}
  _refreshTimer=setTimeout(silentRefresh,30000);
}

function showRefreshLabel(text){
  const el=$("refresh-label");
  if(!el)return;
  el.textContent=text;el.classList.add("show");
  clearTimeout(el._t);el._t=setTimeout(()=>el.classList.remove("show"),2000);
}

async function silentRefresh(){
  // Never redraw under someone mid-edit (teams, a typed field) — try again next tick.
  if(_busyOnPage()){scheduleRefresh();return;}
  showRefreshLabel("• syncing");
  const asked=Date.now();
  try{
    if(IS_GROUP){
      const res=await fetch(API_GROUP);
      const fresh=res.ok?await res.json():null;
      // A vote answered while this was on its way is newer than this copy.
      if(fresh&&!voting&&_changedAt<asked){
        const shown=activeRcData?activeRcData.rollcall_id:null;
        _adoptGroupData(fresh);
        const rcs=groupData.rollcalls||[], cur=rcs[activeTabIdx];
        if((cur?cur.rollcall_id:null)!==shown){
          renderGroup();                 // the first game opened, or the shown one ended
        }else if(!cur){
          renderUpcoming(groupData.upcoming||[]);renderEmptyState();
        }else{
          renderUpcoming(groupData.upcoming||[]);
          if(rcs.length>1){$("tab-card").classList.remove("hidden");renderTabs(rcs);}
          else $("tab-card").classList.add("hidden");
          activeRcData=cur;
          const _rc=activeRcData;
          $("rc-title").textContent=rcs.length>1?`#${activeTabIdx+1} · ${_rc.title}`:_rc.title;
          // Reuse the single meta-row builder (was duplicated inline here,
          // out of sync, and silently dropped the fee line on every 30s
          // background refresh).
          renderRcMeta(_rc);
          detectCurrentVote();renderLists();renderCapBar(activeRcData);
          $("count-badge").textContent=activeRcData.limit?activeRcData.in.length+"/"+activeRcData.limit+" IN":activeRcData.in.length+" IN";
        }
      }
    }else{
      const res=await fetch("/api/v1/web/"+URL_TOKEN);
      if(res.ok){const d=await res.json();if(!voting&&_changedAt<asked)activeRcData=d;detectCurrentVote();renderLists();renderCapBar(activeRcData);}
      else if(res.status===404||res.status===422){
        const d=await res.json().catch(()=>({}));
        showError(d.detail||"This rollcall has ended.");
        return;
      }
    }
  }catch{}
  scheduleRefresh();
}

function showError(msg){$("loading").classList.add("hidden");$("main").classList.add("hidden");$("error-msg").textContent=msg;$("error-screen").classList.remove("hidden");}
$("retry-btn").addEventListener("click",()=>{$("error-screen").classList.add("hidden");$("loading").classList.remove("hidden");activeTabIdx=0;load(0);});

// ── Stats ──────────────────────────────────────────────────────────────────
// "2026-12-09…" → "9 Dec". The chart used to show "12-09", which reads as
// 12 September to anyone used to day-month dates.
function _dayMonth(iso){
  const m=/^(\d{4})-(\d{2})-(\d{2})/.exec(iso||"");
  if(!m)return "";
  return `${Number(m[3])} ${["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"][Number(m[2])-1]||""}`;
}
async function loadWebStats(){
  const sc=$("stats-card");if(!sc)return;
  const params=new URLSearchParams();
  // Identity is proven via the X-Identity-Token header (never a raw
  // user_id in the URL) so the server can verify who is requesting
  // personal stats and prevent IDOR — name stays a query param since it's
  // not sensitive, only used as an unverified fallback when no id_token.
  if(!_idToken&&currentName)params.set("name",currentName);
  const url=`/api/v1/web/group/${URL_TOKEN}/stats${params.size?"?"+params:""}`;
  try{
    const res=await fetch(url,{headers:_idToken?{"X-Identity-Token":_idToken}:{},signal:AbortSignal.timeout(8000)});
    if(!res.ok)return;
    const data=await res.json();
    renderStats(data);
    sc.classList.remove("hidden");
  }catch(_){}
}

let _lastStats=null,_lookedUp=null;
window.showMemberStats=async function(uid,guest){
  if(!_idToken){toast("Sign in (Telegram or email) to see members' stats.",3000);return;}
  const q=new URLSearchParams(uid?{user_id:String(uid)}:{name:String(guest||"")});
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/stats/member?${q}`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    const body=await res.json().catch(()=>({}));
    if(!res.ok)throw new Error(typeof body.detail==="string"?body.detail:"Could not load their stats");
    _lookedUp=body;
    if(_lastStats)renderStats(_lastStats);
    const card=document.querySelector("#stats-card .sp-personal");
    if(card)card.scrollIntoView({behavior:"smooth",block:"center"});
  }catch(e){toast(e.message||"Could not load their stats",3000);}
};
window.closeMemberStats=function(){_lookedUp=null;if(_lastStats)renderStats(_lastStats);};

function renderStats(d){
  const sc=$("stats-card");if(!sc)return;
  _lastStats=d;
  const pct=v=>v==null?"—":`${v}%`;
  const n=v=>v??0;
  const me=d.personal;

  // One person's card — the viewer's own ("You"), or a member someone
  // tapped in a list (web parity for /stats @user).
  const personalCard=(me,label,closable)=>{
    const rankStr=me.rank&&d.total_participants?`#${me.rank} of ${d.total_participants} players`:"";
    const attRate=pct(me.attendance_rate);
    const attW=Math.min(100,me.attendance_rate||0);
    return `
    <div class="sp-personal">
      <div class="sp-you-header">
        <span class="sp-you-label">👤 ${esc(label)}</span>
        ${rankStr?`<span class="sp-rank">${rankStr}</span>`:""}
        ${closable?`<button type="button" class="btn btn-secondary sp-close" aria-label="Close" data-on-click="closeMemberStats">✖</button>`:""}
      </div>
      <div class="sp-mini-stats">
        <div class="sp-mini"><div class="sp-mini-val">${n(me.sessions_attended)}</div><div class="sp-mini-lbl">Played</div></div>
        <div class="sp-mini"><div class="sp-mini-val">${attRate}</div><div class="sp-mini-lbl">Attended</div></div>
        <div class="sp-mini"><div class="sp-mini-val">${n(me.current_streak)}</div><div class="sp-mini-lbl">Streak</div></div>
        <div class="sp-mini"><div class="sp-mini-val">${n(me.best_streak)}</div><div class="sp-mini-lbl">Best</div></div>
      </div>
      <div class="sp-bar-row">
        <div class="sp-bar"><div class="sp-bar-fill" style="width:${attW}%"></div></div>
        <span class="sp-bar-lbl">${attRate} attendance</span>
      </div>
      <div class="sp-vote-row" title="Final answer in each game">
        <span class="sp-pill sp-in">✅ ${n(me.total_in_votes)} IN</span>
        <span class="sp-pill sp-out">❌ ${n(me.total_out_votes)} OUT</span>
        <span class="sp-pill sp-maybe">🤔 ${n(me.total_maybe_votes)} MAYBE</span>
        ${me.ghost_count?`<span class="sp-pill sp-ghost">👻 ${me.ghost_count} ghost</span>`:""}
        ${me.late_drops?`<span class="sp-pill sp-ghost" title="IN → OUT/MAYBE within ${n(d.late_drop_hours)}h of game time">⏰ ${n(me.late_drops)} late drop${me.late_drops===1?"":"s"}</span>`:""}
        ${me.late_arrivals?`<span class="sp-pill sp-ghost" title="Came after the start — marked after the game">🐢 ${n(me.late_arrivals)} late</span>`:""}
      </div>
      ${(me.recent_sessions||[]).length>=3?`
      <div class="sp-spark-label">Last ${me.recent_sessions.length} sessions</div>
      <div class="sp-spark">${(me.recent_sessions).slice().reverse().map(s=>{
        const cls=s.status==="in"?"sp-dot-in":s.status==="out"?"sp-dot-out":s.status==="maybe"?"sp-dot-maybe":s.status==="ghost"?"sp-dot-ghost":s.status==="cancelled"?"sp-dot-cancelled":"sp-dot-miss";
        const ttl=s.status==="miss"?"Didn't vote":s.status==="ghost"?"No-show":s.status==="cancelled"?"Cancelled":(s.status||"").toUpperCase();
        return`<span class="sp-dot ${cls}" title="${esc(ttl)} · ${esc((s.ended_at||'').slice(0,10))}"></span>`;
      }).join('')}</div>`:""}
    </div>`;
  };
  let personalHtml=me?personalCard(me,"You",false):"";
  if(_lookedUp&&_idToken)personalHtml=personalCard(_lookedUp.personal,_lookedUp.display_name,true)+personalHtml;
  // Signed-in members can tap a name to open that person's stats.
  const tap=(uid,guest)=>_idToken&&(uid||guest)
    ?` role="button" tabindex="0" title="See their stats" data-on-click="showMemberStats" data-args="${rcArgs(uid||null,guest||null)}"`:"";

  const myId=_verifiedUserId||(TG_USER&&TG_USER.id)||null;
  const lbRows=(d.leaderboard||[]).map((e,i)=>{
    // By id once signed in (a namesake is not you); a guest by guest name.
    const isMe=me&&(myId?e.user_id===myId
      :(e.kind==="proxy"&&currentName&&(e.display_name||"").toLowerCase()===currentName.toLowerCase()));
    const w=Math.min(100,e.attendance_rate||0);
    const chips=(e.badges||[]).map(b=>`<span class="slb-badge" title="${b.startsWith("🔥")?"Current attendance streak":"Games played milestone"}">${esc(b)}</span>`).join("");
    return `<div class="slb-row${isMe?" slb-you":""}${e.kind==="proxy"?" slb-proxy":""}"${tap(e.kind==="proxy"?null:e.user_id,e.kind==="proxy"?e.display_name:null)}>
      <span class="slb-rank">#${e.rank??i+1}</span>
      <span class="slb-name">${esc(e.display_name||"—")}${chips}${isMe?" ← you":""}</span>
      <div class="slb-bar-wrap"><div class="slb-bar"><div class="slb-fill" style="width:${w}%"></div></div></div>
      <span class="slb-pct">${pct(e.attendance_rate)}</span>
    </div>`;
  }).join("");

  // Group session-turnout trend from recent_history: whole-group total IN
  // count per recent session (oldest→newest) — NOT personal data, so it's
  // labeled and placed under Group Stats, distinct from the "You" block's
  // own per-session sparkline below.
  // A cancelled game keeps its slot (so the dates read as a timeline) but
  // shows no bar: the IN votes on it are not turnout — nobody played — and
  // counting them would also skew the scale for the real games.
  const histArr=(d.recent_history||[]).slice().reverse();
  const played=histArr.filter(h=>!h.is_cancelled);
  const maxIn=Math.max(...played.map(h=>h.in_count||0),1);
  const trendHtml=played.length>=2?`
  <div class="sp-trend-label">📈 Recent group turnout</div>
  <div class="sp-trend">
    ${histArr.map(h=>{
      const label=_dayMonth(h.ended_at);
      if(h.is_cancelled)return`<div class="sp-tbar-wrap sp-tbar-cancelled" title="${esc(h.title||'')} · cancelled">
        <div class="sp-tbar-val">✕</div>
        <div class="sp-tbar"></div>
        <div class="sp-tbar-lbl">${esc(label)}</div>
      </div>`;
      const barH=Math.round((h.in_count||0)/maxIn*64)+6;   // px, 6–70
      return`<div class="sp-tbar-wrap" title="${esc(h.title||'')} · ${h.in_count} total IN">
        <div class="sp-tbar-val">${h.in_count}</div>
        <div class="sp-tbar" style="height:${barH}px"></div>
        <div class="sp-tbar-lbl">${esc(label)}</div>
      </div>`;
    }).join('')}
  </div>
  ${histArr.length>played.length?`<div class="sp-trend-note">✕ = cancelled</div>`:""}`:'';

  // Session history — full list (title, date, in/out/maybe), web parity for
  // the admin console's Stats tab. Newest-first, same order the backend
  // returns (the trend chart above reverses its own copy for oldest→newest
  // bars; this list intentionally doesn't).
  const shistRows=(d.recent_history||[]).map(h=>{
    const date=(h.ended_at||"").slice(0,10);
    if(h.is_cancelled)return `<div class="shist-row shist-cancelled">
      <span class="shist-title" title="${esc(h.title||"Untitled")}">${esc(h.title||"Untitled")}</span>
      <span class="shist-date">${esc(date)}</span>
      <span class="shist-pills"><span class="sp-pill sp-cancelled">Cancelled</span></span>
    </div>`;
    return `<div class="shist-row">
      <span class="shist-title" title="${esc(h.title||"Untitled")}">${esc(h.title||"Untitled")}</span>
      <span class="shist-date">${esc(date)}</span>
      <span class="shist-pills">
        <span class="sp-pill sp-in">${n(h.in_count)}</span>
        <span class="sp-pill sp-out">${n(h.out_count)}</span>
        ${h.maybe_count?`<span class="sp-pill sp-maybe">${n(h.maybe_count)}</span>`:""}
      </span>
    </div>`;
  }).join("");

  // Ghost leaderboard — who's ghosted (voted IN, didn't show), most first.
  // Same "read"-scope data the admin console's Stats tab shows; kept public
  // to all members here too, consistent with the leaderboard above already
  // being group-visible rather than admin-only.
  const ghostRows=(d.ghost_leaderboard||[]).map(g=>`<div class="ghost-row"${tap(g.user_id,g.proxy_name)}>
    <span class="ghost-name">${esc(g.name||"—")}</span>
    <span class="ghost-count">👻 ${n(g.ghost_count)}</span>
  </div>`).join("");

  // Late drops — IN, then OUT/MAYBE close to game time (recorded only).
  const lateRows=(d.late_drop_leaderboard||[]).map(g=>`<div class="ghost-row"${tap(g.user_id,null)}>
    <span class="ghost-name">${esc(g.name||"—")}</span>
    <span class="ghost-count">⏰ ${n(g.late_drops)}</span>
  </div>`).join("");

  // Response-time leaderboard — how quickly each member TYPICALLY casts
  // their first vote (median, see services.stats.response_time_board).
  // The single quickest vote is shown on its own line above the list.
  const fmtSecs=s=>{
    if(s==null)return "—";         // no time on record — not "under 1s"
    s=n(s);
    if(s<1)return "under 1s";      // "in 0s" read as a glitch
    if(s<60)return `${s}s`;
    const m=Math.floor(s/60),r=s%60;
    return r?`${m}m ${r}s`:`${m}m`;
  };
  // Two members can share a first name; the @username tells them apart.
  // Nobody slower than a second (a test group, or votes typed the instant a
  // rollcall opened) ranks no one — "0s, 0s, 0s" tells a member nothing.
  const _rtAll=d.response_time_leaderboard||[];
  const rtList=_rtAll.some(r=>n(r.median_response_seconds??r.avg_response_seconds)>=1)?_rtAll:[];
  const rtNameCount={};
  rtList.forEach(r=>{const k=(r.display_name||"").toLowerCase();rtNameCount[k]=(rtNameCount[k]||0)+1;});
  const rtName=r=>{
    const nm=r.display_name||r.username||"—";
    return rtNameCount[(r.display_name||"").toLowerCase()]>1&&r.username?`${nm} (@${r.username})`:nm;
  };
  const rtRows=rtList.map((r,i)=>`<div class="rt-row">
    <span class="rt-rank">#${i+1}</span>
    <span class="rt-name">${esc(rtName(r))}</span>
    <span class="rt-avg" title="Typical (median) time to first vote over ${r.rollcall_count} rollcall${r.rollcall_count===1?"":"s"}">${fmtSecs(r.median_response_seconds??r.avg_response_seconds)}</span>
    <span class="rt-best">best ${fmtSecs(r.best_response_seconds)}</span>
  </div>`).join("");
  const rec=d.response_time_record;
  const rtRecord=rec&&rtList.length?`<div class="rt-record">🏅 Quickest vote ever: <strong>${esc(rec.display_name||rec.username||"—")}</strong> in ${fmtSecs(rec.seconds)}</div>`:"";
  const rtNote=d.response_time_min_votes>1?`<div class="rt-note">Typical time to first vote · members with ${d.response_time_min_votes}+ votes</div>`:`<div class="rt-note">Typical time to first vote</div>`;

  // When the group votes — busiest weekday/hour in the game's timezone
  // (services.stats.voting_peak_times). Same numbers as /stats group.
  const pk=d.vote_peak;
  let peakHtml="";
  if(pk&&pk.total_votes){
    const maxH=Math.max(...pk.by_hour,1);
    const hl=h=>`${(h%12)||12}${h<12?"a":"p"}`;
    const bars=pk.by_hour.map((c,h)=>`<div class="vp-col${h===pk.busiest_hour?" vp-peak":""}" title="${hl(h)} · ${c} vote${c===1?"":"s"}"><div class="vp-bar" style="height:${c?Math.round(c/maxH*44)+4:0}px"></div></div>`).join("");
    const top=pk.top_slots.map((t,i)=>`<div class="ghost-row"><span class="rt-rank">#${i+1}</span><span class="ghost-name">${esc(t.label)}</span><span class="rt-best">${t.votes} · ${t.share}%</span></div>`).join("");
    peakHtml=`<div class="stats-section-hdr">🕘 When people vote <small>(last ${n(pk.days)} days)</small></div>
    <div class="vp-summary">Busiest day <strong>${esc(pk.busiest_day||"—")}</strong> · busiest hour <strong>${esc(pk.busiest_hour_label||"—")}</strong></div>
    <div class="vp-chart" aria-label="Votes by hour of day">${bars}</div>
    <div class="vp-axis"><span>12a</span><span>6a</span><span>12p</span><span>6p</span><span>11p</span></div>
    <div class="ghost-list">${top}</div>`;
  }

  // Which game days fill up — one row per (day played, limit), every member
  // sees it, same numbers as /stats days (services.stats.fill_by_weekday).
  const fd=d.fill_days;
  let fillHtml="";
  const fdUnknown=(fd&&fd.unknown_day)||[];
  if(fd&&((fd.weekdays||[]).length||fdUnknown.length)){
    const fillDur=s=>s==null?"":s<3600?`~${Math.max(1,Math.round(s/60))}m`:s<172800?`~${Math.round(s/3600)}h`:`~${Math.round(s/86400)}d`;
    // Two lines so nothing is cut off on a phone: what the games were, then
    // how they went (avg, peak demand, time to fill).
    const fillRow=(w,label)=>{
      const head=`${w.limit?`limit ${w.limit}`:"no limit"} · ${w.games} game${w.games===1?"":"s"}`;
      const how=`avg ${w.avg_in}${w.limit?"":" IN"} · peak ${w.peak_signups}`
        +(w.median_fill_seconds!=null?` · full ${fillDur(w.median_fill_seconds)} after start`:"");
      const fill=w.limit?`${w.filled}/${w.games} · ${w.fill_pct}%`:"—";
      return `<div class="ghost-row">
        <span class="rt-rank">${esc(label)}</span>
        <span class="fill-detail"><span class="fill-head">${esc(head)}</span><span class="fill-how">${esc(how)}</span></span>
        <span class="rt-best">${esc(fill)}</span>
      </div>`;
    };
    const rows=(fd.weekdays||[]).map(w=>fillRow(w,w.weekday.slice(0,3))).join("");
    const at=(day,lim)=>`${esc(day)}s${fd.single_limit||!lim?"":` at limit ${lim}`}`;
    const tip=fd.best?`💡 ${at(fd.best,fd.best_limit)} fill most reliably${fd.worst?` — ${at(fd.worst,fd.worst_limit)} least often`:""}.`
      :((fd.weekdays||[]).length&&!fd.limited_games?"💡 No game had a limit, so nothing can fill.":"");
    const dated=(fd.one_off_note?`<div class="rt-note">➕ ${esc(fd.one_off_note)}</div>`:"")
      +(fd.dating_note?`<div class="rt-note">ℹ️ ${esc(fd.dating_note)}</div>`:"");
    const unknownHtml=fdUnknown.length?`<div class="stats-section-hdr">❔ Day unknown</div>
    <div class="ghost-list">${fdUnknown.map(w=>fillRow(w,"?")).join("")}</div>
    <div class="rt-note">${esc(fd.unknown_day_hint||"")}</div>`:"";
    fillHtml=`<div class="stats-section-hdr">📅 Which game days fill up <small>(all games)</small></div>
    ${fd.by_day_note?`<div class="vp-summary">📊 ${esc(fd.by_day_note)}</div>`:""}
    ${tip?`<div class="vp-summary">${tip}</div>`:""}
    ${rows?`<div class="ghost-list">${rows}</div>`:""}
    ${dated}
    ${unknownHtml}
    <div class="rt-note">Day = when the game was played. Filled = the IN list reached the limit (waitlist and late drop-outs count). Peak = most who wanted in, waitlist included. Cancelled games don't count.</div>`;
  }

  sc.innerHTML=`
  <div class="stats-section-hdr">📊 Group Stats</div>
  <div class="sp-group-row">
    <div class="sp-g"><div class="sp-g-val">${n(d.total_rollcalls)}</div><div class="sp-g-lbl">Games</div></div>
    <div class="sp-g"><div class="sp-g-val">${n(d.avg_attendance)}</div><div class="sp-g-lbl">Avg Attendance</div></div>
    <div class="sp-g"><div class="sp-g-val">${n(d.total_participants)}</div><div class="sp-g-lbl">Players</div></div>
  </div>
  ${trendHtml}
  ${personalHtml}
  ${lbRows?`<div class="stats-section-hdr">🏆 Leaderboard</div><div class="rt-note">${_idToken?"Tap a name to see their stats.":"Sign in to tap a name and see their stats."}</div><div class="slb-list">${lbRows}</div>`:""}
  ${shistRows?`<div class="stats-section-hdr">🗓 Session History</div><div class="shist-list">${shistRows}</div>`:""}
  ${rtRows?`<div class="stats-section-hdr">⚡ Fastest Voters</div>${rtRecord}${rtNote}<div class="rt-list">${rtRows}</div>`:""}
  ${fillHtml}
  ${peakHtml}
  ${_appUsageHtml(d.app_usage)}
  ${ghostRows?`<div class="stats-section-hdr">👻 Ghosts</div><div class="ghost-list">${ghostRows}</div>`:""}
  ${lateRows?`<div class="stats-section-hdr" title="IN → OUT/MAYBE within ${n(d.late_drop_hours)}h of game time">⏰ Late drops <small>(within ${n(d.late_drop_hours)}h of game)</small></div><div class="ghost-list">${lateRows}</div>`:""}
  ${_reviewHtml()}`;
}

// Year / month in review — the same text the group gets on the 1st
// (services/review.py via /web/group/{token}/review; /stats year|month).
let _reviewShown=null;
function _reviewHtml(){
  const now=new Date(),y=now.getFullYear(),m=now.getMonth()+1;
  const lm=m===1?[y-1,12]:[y,m-1];
  const btn=(label,yy,mm)=>`<button class="btn btn-secondary teams-btn" data-on-click="showReview" data-args="${rcArgs(yy,mm)}">${label}</button>`;
  const names=["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
  return `<div class="stats-section-hdr">🎉 Reviews</div>
  <div class="review-btns">${btn(`${y} so far`,y,0)}${btn(String(y-1),y-1,0)}${btn(`${names[m-1]} so far`,y,m)}${btn(`${names[lm[1]-1]} ${lm[0]}`,lm[0],lm[1])}</div>
  <div id="review-out" class="review-text${_reviewShown?"":" hidden"}">${_reviewShown?esc(_reviewShown):""}</div>`;
}
window.showReview=async function(year,month){
  const q=new URLSearchParams({year:String(year)});
  if(Number(month))q.set("month",String(month));
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/review?${q}`,{signal:AbortSignal.timeout(10000)});
    const body=await res.json().catch(()=>({}));
    if(!res.ok)throw new Error(typeof body.detail==="string"?body.detail:"Could not load the review");
    _reviewShown=body.text;
    const out=$("review-out");
    if(out){out.textContent=body.text;out.classList.remove("hidden");out.scrollIntoView({behavior:"smooth",block:"nearest"});}
  }catch(e){toast(e.message||"Could not load the review",3000);}
};

// "How the group uses the app" on the stats page — sent only to the app
// owner (services/app_usage.can_see); everyone else gets no app_usage.
function _appUsageHtml(u){
  if(!u)return "";
  const n=v=>Number(v||0).toLocaleString();
  const icon={miniapp:"✈️",browser:"🌐",app:"📲"};
  const used=(u.surfaces||[]).filter(s=>s.opens||s.people);
  const most=Math.max(1,...used.map(s=>s.opens));
  const rows=used.map(s=>`<div class="au-row">
      <span class="au-name">${icon[s.surface]||""} ${esc(s.label)}</span>
      <span class="au-bar"><span style="width:${Math.max(4,Math.round(100*s.opens/most))}%"></span></span>
      <span class="au-num">${n(s.opens)} opens · ${n(s.people)} ${s.people===1?"person":"people"}</span>
    </div>`).join("");
  const votes=u.all_votes?`<div class="vp-summary">🗳 <strong>${n(u.web_votes)}</strong> of ${n(u.all_votes)} votes were cast on the web (<strong>${n(u.web_vote_share)}%</strong>); the rest in Telegram.</div>`:"";
  // Unique across all three: someone on both the Mini App and a browser is
  // in both rows above but counted once here.
  const uniq=used.length?`<div class="vp-summary">👤 <strong>${n(u.signed_in_people)}</strong> unique ${u.signed_in_people===1?"person":"people"} signed in${u.guest_visits?` · ${n(u.guest_visits)} visit${u.guest_visits===1?"":"s"} not signed in`:""}</div>`:"";
  return `<div class="stats-section-hdr">📱 How the group uses the app <small>(last ${n(u.days)} days)</small></div>
    <div class="rt-note">🔒 Only you see this, as the app owner. Group admins and members don't.</div>
    ${uniq}
    ${rows?`<div class="au-list">${rows}</div>`:'<div class="vp-summary">Nobody has opened the group page yet.</div>'}
    ${votes}
    <div class="vp-summary">🔔 ${n(u.bell_on)} with the bell on · ✉️ ${n(u.email_only_members)} member${u.email_only_members===1?"":"s"} without Telegram</div>
    <div class="rt-note">Opens = times the page was opened. People who aren't signed in are counted once per day they visit.</div>`;
}

// ── Presence / heartbeat ──────────────────────────────────────────────────
let _sessionId = sessionStorage.getItem("rc_sid");
if (!_sessionId) {
  _sessionId = ([1e7]+-1e3+-4e3+-8e3+-1e11).replace(/[018]/g, c =>
    (c ^ crypto.getRandomValues(new Uint8Array(1))[0] & 15 >> c / 4).toString(16));
  sessionStorage.setItem("rc_sid", _sessionId);
}

// Where this page is running, for the group's usage stats
// (services/app_usage): Telegram's Mini App, the installed app, or a browser.
function _surface(){
  if(_inTelegramApp())return "miniapp";
  if(window.navigator.standalone===true||(window.matchMedia&&window.matchMedia("(display-mode: standalone)").matches))return "app";
  return "browser";
}

async function sendHeartbeat() {
  if (!IS_GROUP) return;
  try {
    const headers = {"Content-Type": "application/json"};
    if (_idToken) headers["X-Identity-Token"] = _idToken;   // counts a signed-in person once, not per visit
    await fetch(`/api/v1/web/group/${URL_TOKEN}/heartbeat`, {
      method: "POST",
      headers,
      body: JSON.stringify({session_id: _sessionId, surface: _surface()}),
      signal: AbortSignal.timeout(5000),
    });
  } catch(_) {}
}

async function fetchPresence() {
  if (!IS_GROUP) return;
  try {
    const r = await fetch(`/api/v1/web/group/${URL_TOKEN}/presence`, {signal: AbortSignal.timeout(5000)});
    if (!r.ok) return;
    const d = await r.json();
    _syncLists(d.rev);
    const badge = $("presence-badge");
    if (!badge) return;
    const now = Number(d.active_now) || 0;     // numbers only: they go into innerHTML below
    const total = Number(d.total_views) || 0;
    if (total > 0) {
      // The number always shows; the word only where the header has room
      // (on a phone "👁 8 viewing" ran under the Install / 🔔 / ⚙ buttons).
      badge.innerHTML = now >= 1 ? `👁 ${now}<span class="pb-word"> viewing</span>` : `👁 ${total}<span class="pb-word"> views</span>`;
      badge.title = `${now} viewing now · ${total} total views`;
      badge.setAttribute("aria-label", badge.title);
      badge.classList.remove("hidden");
    }
  } catch(_) {}
}

// Everything on the page follows the group (services/sync.chat_rev): the
// 20 s presence poll carries a fingerprint of all of it — lists, teams,
// settings, dues, stats, no-shows, admin lists — and a new one redraws what
// is on screen, whichever surface (Telegram, another browser, the API) made
// the change. Only while on screen (a hidden page reloads when it comes
// back); never mid-typing or mid-drag, and not for a minute after a form
// was touched (ticked boxes in a half-done settle are not thrown away).
let _listsRev=null,_formTouchedAt=0;
const FORM_SYNC_QUIET_MS=60000;
["input","change"].forEach(ev=>document.addEventListener(ev,e=>{
  const t=e.target;
  if(t&&/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName||""))_formTouchedAt=Date.now();
},true));
async function _syncLists(rev){
  if(!rev)return;
  if(_listsRev===null){_listsRev=rev;return;}
  if(rev===_listsRev||!IS_GROUP||!groupData||document.visibilityState!=="visible"
     ||_returnBusy||_busyOnPage()||Date.now()-_formTouchedAt<FORM_SYNC_QUIET_MS)return;
  _returnBusy=true;
  try{await _syncPage();_listsRev=rev;}   // a failed reload tries again next poll
  catch(e){/* keep what's on screen */}
  finally{_returnBusy=false;}
}
async function _syncPage(){
  await loadGroup();                      // lists, teams, activity, stats card, membership
  const extra=[];
  // Settings cards, admin lists and the dues/settle cards are drawn by the
  // admin check; a member's dues card is loaded on its own.
  extra.push(_isWebAdmin?_checkWebAdmin():loadDuesSection());
  if(_view==="stats")extra.push(loadMyRecap());
  if(_view==="admin"&&_adminSection&&ADMIN_SECTIONS[_adminSection]&&ADMIN_SECTIONS[_adminSection].load)
    extra.push(_reloadAdminSection(_adminSection));
  await Promise.all(extra.map(p=>Promise.resolve(p).catch(()=>{})));
}
// Sections that keep their list in a cache: drop it, then load as on open.
function _reloadAdminSection(name){
  if(name==="templates")_templatesCache=null;
  if(name==="merge")_identitiesCache=null;
  return ADMIN_SECTIONS[name].load();
}

if (IS_GROUP) {
  sendHeartbeat();
  setInterval(sendHeartbeat, 30000);
  setInterval(fetchPresence, 20000);
}

// ── Telegram connectivity banner ───────────────────────────────────────────
(async function checkTgStatus(){
  if(!IS_GROUP)return;
  try{
    const r=await fetch("/api/v1/health",{signal:AbortSignal.timeout(4000)});
    if(!r.ok)return;
    const d=await r.json();
    if(d.telegram_ok===false){
      const bar=$("tg-offline-bar");
      if(bar)bar.classList.remove("hidden");
    }
  }catch(_){}
})();

// ── Telegram deep-link identity verification ───────────────────────────────
let _verifyCode=null, _verifyPollTimer=null;

// Always-visible escape hatch: a real anchor the user can click themselves.
// A programmatic window.open can be refused for reasons the page cannot see
// (popup blocker, in-app webview, iOS Safari) and there is no error to catch —
// the click just appears to do nothing, which is exactly the "sign-in works
// sometimes" report. An <a> click always carries its own user activation.
function _showVerifyDeepLink(deepLink){
  const row=document.getElementById("tg-deeplink-row");
  const link=document.getElementById("tg-deeplink-a");
  if(!row||!link)return;
  link.href=deepLink;
  row.classList.remove("hidden");
}
function _hideVerifyDeepLink(){
  const row=document.getElementById("tg-deeplink-row");
  if(row)row.classList.add("hidden");
}

let _verifyStopTimer=null;
window.startTgVerify=async function(){
  _stopVerifyPoll();                     // a second start replaces the first
  const btn=document.getElementById("verify-tg-btn")||document.getElementById("picker-tg-btn");
  const _origBtnText=btn?.textContent||"";
  if(btn){btn.textContent="⏳ Opening Telegram…";btn.disabled=true;}
  // Disable the name input while verification is in progress so the user
  // can't accidentally type a different name after starting the flow.
  const nameInput=$("name-input");
  if(nameInput){nameInput.disabled=true;nameInput.placeholder="Verifying with Telegram…";}
  // Claim the popup NOW, while the click that triggered this is still the
  // current user activation. Browsers drop that activation across an await,
  // so the old `window.open(deep_link)` after the fetch was blocked on
  // Safari and often on Chrome — silently, since a blocked open just
  // returns null. Open blank first, redirect it once the link is known.
  let win=null;
  try{win=window.open("","_blank");}catch(_){win=null;}
  try{
    const res=await fetch("/api/v1/auth/tg-verify/start",{
      method:"POST",headers:{"Content-Type":"application/json"},
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok)throw new Error("Server error");
    const{code,deep_link}=await res.json();
    _verifyCode=code;
    if(win){try{win.location.href=deep_link;}catch(_){win=null;}}
    // Shown whether or not the popup landed: even when it works, the tab can
    // open behind, and the user needs a way back to it.
    _showVerifyDeepLink(deep_link);
    toast(win?"Telegram opened — tap Start, then “Yes, sign me in”, and return here"
             :"Tap “Open Telegram” below to finish signing in",5000);
    if(btn){btn.textContent="⏳ Waiting for Telegram…";}
    _verifyPollTimer=setInterval(_pollVerify,2000);
    // Auto-stop after 11 minutes (code TTL is 10 min)
    _verifyStopTimer=setTimeout(()=>{
      if(_verifyPollTimer){
        _stopVerifyPoll();
        if(nameInput){nameInput.disabled=false;nameInput.placeholder="";}
        if(btn){btn.textContent=_origBtnText||"🔗 Verify with Telegram";btn.disabled=false;}
      }
    },660000);
  }catch(e){
    if(win){try{win.close();}catch(_){}}
    toast("Could not start verification — try again",3500);
    if(nameInput){nameInput.disabled=false;nameInput.placeholder="";}
    if(btn){btn.textContent=_origBtnText||"🔗 Verify with Telegram";btn.disabled=false;}
  }
};

// Shared by the deep-link poll and the Login Widget callback below — both
// end up with the same {user_id,name,username,id_token} shape from the
// server, just via a different verification path.
function _adoptVerifiedIdentity(data){
  // Signed in by email on this device, now Telegram: the page holds proof of
  // both, so it can offer to make them one account (_offerMergeLocal).
  const prevTok=_idToken, prevUid=_verifiedUserId;
  setTimeout(()=>{if(prevTok&&_isLocalUid(prevUid)&&!_isLocalUid(data.user_id))_offerMergeLocal(prevTok);},0);
  _verifiedUserId=data.user_id;
  _verifiedName=data.name;
  _verifiedUsername=data.username||null;
  _idToken=data.id_token||null;
  localStorage.setItem(LS_TG_USER_ID,String(_verifiedUserId));
  localStorage.setItem(LS_TG_NAME,_verifiedName);
  if(_verifiedUsername)localStorage.setItem(LS_TG_USERNAME,_verifiedUsername);
  if(_idToken)localStorage.setItem(LS_ID_TOKEN,_idToken);
  // Auto-populate name from verified Telegram identity and lock it
  currentName=_verifiedName;
  localStorage.setItem(LS_NAME,currentName);
  _hideVerifyDeepLink();
  // Verification can land while the dialog is still open (the user comes back
  // to this tab from Telegram) — close it rather than leaving them staring at
  // a sign-in sheet they've already completed.
  if(_signinHome)closeSignIn();
  toast(`✅ Verified as ${data.name}! Your identity is now locked to your Telegram account.`,4500);
  renderIdentity();detectCurrentVote();
  _checkWebAdmin().catch(()=>{});
  // On the home screen, signing in is what makes the server's group list
  // available — fetch it now. Without this a freshly installed app (which
  // starts with empty storage, so no recent groups) stayed on "No groups yet"
  // after a successful sign-in until the user thought to restart it.
  if(!URL_TOKEN)_loadHomeGroups().catch(()=>{});
  // Re-link any existing push subscription with the now-known user ID
  _relinkPushSubscription();
  _resumeAfterSignIn();
  _loadMembership(true);
}

async function _pollVerify(){
  if(!_verifyCode)return;
  try{
    const res=await fetch(`/api/v1/auth/tg-verify/status/${_verifyCode}`,{signal:AbortSignal.timeout(5000)});
    if(res.status===404||res.status===410){
      _stopVerifyPoll();
      const _vb=document.getElementById("verify-tg-btn")||document.getElementById("picker-tg-btn");
      if(_vb){_vb.textContent=_vb.id==="picker-tg-btn"?"✈ Continue with Telegram":"🔗 Verify with Telegram";_vb.disabled=false;}
      toast("Verification link expired — try again",4000);
      renderIdentity();
      return;
    }
    if(!res.ok)return;
    const data=await res.json();
    if(!data.verified)return;
    _stopVerifyPoll();
    // Re-enable name input (it was disabled during polling — now locked via identity)
    const nameInput=$("name-input");
    if(nameInput){nameInput.disabled=false;nameInput.placeholder="";}
    _adoptVerifiedIdentity(data);
  }catch(_){}
}

// Coming back from Telegram is the moment verification has just finished.
// Phones freeze timers in a backgrounded page — an installed app especially —
// so check at once instead of leaving the user waiting for the next tick.
document.addEventListener("visibilitychange",()=>{
  if(document.visibilityState==="visible"&&_verifyCode)_pollVerify();
});

// Coming back to the page (from Telegram, another tab, a locked phone):
// re-read the group so teams, votes and the lineup show what changed
// elsewhere meanwhile. Never mid-interaction — a drag, a player picked to
// place, or a field being typed in — and not for a glance under 5 seconds.
let _hiddenAt=0, _returnBusy=false;
// Someone working on the teams card (a tap, a menu, a change sent) holds off
// every background redraw for a while — the 30s sync re-draws the lists right
// above the card, and a vote landing mid-edit moved the card under a finger.
// A tap is a "click": a finger scrolling past the card fires pointerdown but
// no click, and must not pause the sync. Drags are covered by _luDrag and by
// _teamsAction, which every change goes through.
const TEAMS_EDIT_QUIET_MS=90000;
let _teamsTouchedAt=0;
["click","focusin","change"].forEach(ev=>document.addEventListener(ev,e=>{
  // Signed out, nothing on the card can change — a tap there pauses nothing.
  if(_idToken&&e.target&&e.target.closest&&e.target.closest("#teams-card"))_teamsTouchedAt=Date.now();
},true));
// A field counts as "being typed in" while a redraw could lose something:
// text in it (or a half-typed number/date the browser reads as ""), or a key,
// tap or change on it in the last few seconds — clearing a field to retype it
// leaves it empty mid-edit. A menu left focused after a pick, or an empty
// field left focused on a desktop, must not stop the sync for good.
const FIELD_QUIET_MS=15000;
let _fieldTouchedAt=0;
["keydown","input","pointerdown","change"].forEach(ev=>document.addEventListener(ev,e=>{
  const t=e.target;
  if(t&&/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName||""))_fieldTouchedAt=Date.now();
},true));
function _fieldBusy(a){
  if(!a||!/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName||""))return false;
  if(_fieldTouchedAt&&Date.now()-_fieldTouchedAt<FIELD_QUIET_MS)return true;
  if(a.tagName==="SELECT")return false;
  if(a.tagName==="TEXTAREA")return !!a.value;
  if(!/^(text|search|email|number|tel|url|password|date|time|datetime-local|month|week|)$/.test(a.type||""))return false;
  return !!a.value||!!(a.validity&&a.validity.badInput);
}
function _busyOnPage(){
  return !!(_luDrag||_luSel||_fieldBusy(document.activeElement)
    ||(_teamsTouchedAt&&Date.now()-_teamsTouchedAt<TEAMS_EDIT_QUIET_MS));
}
async function _refreshOnReturn(){
  if(!IS_GROUP||!groupData||_returnBusy||_busyOnPage())return;
  _returnBusy=true;
  try{await loadGroup();}catch(e){/* keep what's on screen; the next return tries again */}
  finally{_returnBusy=false;}
}
document.addEventListener("visibilitychange",()=>{
  if(document.visibilityState==="hidden"){_hiddenAt=Date.now();return;}
  if(_hiddenAt&&Date.now()-_hiddenAt>=5000)_refreshOnReturn();
  _hiddenAt=0;
});
if(tg&&typeof tg.onEvent==="function"){
  // The Mini App inside Telegram: "activated" fires when it comes back to the front.
  try{tg.onEvent("activated",()=>_refreshOnReturn());}catch(e){}
}

function _stopVerifyPoll(){
  if(_verifyPollTimer){clearInterval(_verifyPollTimer);_verifyPollTimer=null;}
  if(_verifyStopTimer){clearTimeout(_verifyStopTimer);_verifyStopTimer=null;}
  _verifyCode=null;
}

// ── Telegram Login Widget — additional sign-in option for when Telegram
// isn't on this device (the deep link above only helps if it is). Lazy
// loaded the first time it needs to be visible; same backend endpoints
// the portal already uses. ──
let _tgWidgetLoaded=false;

async function _loadLoginWidget(){
  if(_tgWidgetLoaded)return;
  _tgWidgetLoaded=true; // don't retry every render even if this attempt fails
  try{
    const res=await fetch("/api/v1/auth/tg-login/config",{signal:AbortSignal.timeout(6000)});
    if(!res.ok)return;
    const cfg=await res.json();
    if(!cfg.bot_username)return;
    // Only offer the widget where the deployment says it will actually work
    // (domain registered via /setdomain in BotFather). Otherwise Telegram
    // renders its own error — "Username invalid" / "Bot domain invalid" —
    // inside an iframe we can't read, and the visitor is left reading a
    // stranger's error message under a heading promising a QR scan.
    if(!cfg.widget_enabled)return;
    const s=document.createElement("script");
    s.async=true;
    s.src="https://telegram.org/js/telegram-widget.js?22";
    s.setAttribute("data-telegram-login",cfg.bot_username);
    s.setAttribute("data-size","large");
    s.setAttribute("data-onauth","onTelegramAuth(user)");
    s.setAttribute("data-request-access","write");
    const mount=$("tg-login-widget");
    if(!mount)return;
    mount.appendChild(s);
    // Reveal the block only once Telegram has actually put something there.
    // The script is cross-origin and fires no callback, so poll briefly; if
    // nothing lands, the block stays hidden rather than leaving a labelled
    // empty gap where a button should be.
    let tries=0;
    const t=setInterval(()=>{
      if(mount.querySelector("iframe")){
        clearInterval(t);
        $("tg-widget-wrap")?.classList.remove("hidden");
      }else if(++tries>=20){          // ~5s
        clearInterval(t);
      }
    },250);
  }catch(_){}
}

window.onTelegramAuth=async function(user){
  try{
    const res=await fetch("/api/v1/auth/tg-login",{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify(user),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok)throw new Error("Verification failed");
    const data=await res.json();
    if(!data.verified)throw new Error("Verification failed");
    _adoptVerifiedIdentity(data);
  }catch(e){toast("Telegram sign-in failed — try again",3500);}
};

async function _relinkPushSubscription(){
  try{
    if(!_swReg||!_idToken||!("PushManager" in window))return;
    const existing=await _swReg.pushManager.getSubscription();
    if(!existing)return;
    // Tell every group this browser follows who it belongs to — not just
    // this page's. This used to re-subscribe the CURRENT group instead,
    // which also silently moved the browser's notifications to whichever
    // group page you happened to sign in on. The server derives the
    // identity from the token, so a device can't be filed under someone else.
    await fetch("/api/v1/web/push-relink",{
      method:"POST",headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
      body:JSON.stringify({endpoint:existing.endpoint}),
      signal:AbortSignal.timeout(5000),
    });
  }catch(_){}
}

// A guest (no Telegram) is reached by the name they vote under — "you're IN
// from the waitlist" has no other way to find them. When that name changes
// with the bell already on, tell the server; the subscription is the same.
async function _syncPushGuestName(){
  try{
    if(_idToken||!currentName||!_pushOnHere||!_swReg||!("PushManager" in window))return;
    const sub=await _swReg.pushManager.getSubscription();
    if(!sub)return;
    const j=sub.toJSON();
    await fetch(`/api/v1/web/group/${URL_TOKEN}/push-subscribe`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({endpoint:j.endpoint,keys:{p256dh:j.keys.p256dh,auth:j.keys.auth},
                           guest_name:currentName}),
      signal:AbortSignal.timeout(5000),
    });
  }catch(_){}
}

// ── A new version of this page ──────────────────────────────────────────────
// Opening the app always loads the newest page. But a phone keeps an installed
// app in memory for days, so coming back to it showed the old one until it was
// closed (or the shortcut deleted). On coming back, and now and then while
// open, ask which version is live; the server's number moves only when this
// page's own files changed (api/asset_version.app_build). Never reloads by
// itself: somebody may be typing.
const _APP_BUILD=document.querySelector('meta[name="app-build"]')?.content||"";
const UPDATE_LATER_MS=3600000;
let _updateAsked=0,_updateLater=0;
async function _checkForUpdate(){
  if(!_APP_BUILD||document.visibilityState!=="visible"||Date.now()-_updateAsked<30000)return;
  _updateAsked=Date.now();
  try{
    const r=await fetch("/api/v1/web/app-build",{cache:"no-store",signal:AbortSignal.timeout(5000)});
    if(!r.ok)return;
    const{build}=await r.json();
    const isNew=!!build&&build!==_APP_BUILD;
    $("update-bar").classList.toggle("hidden",!isNew||Date.now()-_updateLater<UPDATE_LATER_MS);
  }catch(_){}      // offline: next time
}
window.updateNow=function(){
  const b=document.querySelector("#update-bar .update-now");
  if(b){b.disabled=true;b.textContent="Updating…";}
  location.reload();
};
window.updateLater=function(){_updateLater=Date.now();$("update-bar").classList.add("hidden");};
document.addEventListener("visibilitychange",_checkForUpdate);
window.addEventListener("pageshow",e=>{if(e.persisted)_checkForUpdate();});
window.addEventListener("online",_checkForUpdate);
setInterval(_checkForUpdate,600000);
_checkForUpdate();

// ── PWA: service worker + push notifications ───────────────────────────────
let _swReg = null;

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/web/sw.js", { scope: "/web/" })
    .then(reg => {
      _swReg = reg;
      _initPushUI();
    })
    .catch(e => console.warn("[sw] registration failed", e));
}

// Always install to the home screen (/web/) so multi-group users land on their
// full group list. The group-specific dynamic manifest is not used for install —
// groups are auto-saved to localStorage when visited and appear on the home screen.
{
  const _ml = document.createElement("link");
  _ml.rel = "manifest";
  _ml.href = "/web/manifest.json";
  document.head.appendChild(_ml);
}

function _urlB64ToUint8Array(b64) {
  const pad = "=".repeat((4 - b64.length % 4) % 4);
  const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from([...raw].map(c => c.charCodeAt(0)));
}

// iPhone/iPad Safari has no install prompt and no PushManager until the page
// is added to the home screen (iOS 16.4+). Detected so both buttons can say
// how to get there instead of silently not existing. iPadOS reports itself as
// a Mac, hence the touch-points check.
const _IS_IOS=/iP(hone|ad|od)/.test(navigator.userAgent)||
  (navigator.platform==="MacIntel"&&navigator.maxTouchPoints>1);
const _IS_STANDALONE=window.navigator.standalone===true||
  (window.matchMedia&&window.matchMedia("(display-mode: standalone)").matches);
const _IOS_NEEDS_INSTALL=_IS_IOS&&!_IS_STANDALONE;

function _iosInstallHelp(why){
  toast(`${why}On iPhone: tap Share ⬆︎ in Safari, then “Add to Home Screen”, and open RollCall from there.`,7000);
}

function _initPushUI() {
  const btn = $("notify-btn");
  if (!btn) return;
  // Show the bell button only in group mode (not TG mini-app — Telegram has its own notifications)
  if (_inTelegramApp()) return;
  if (!("PushManager" in window) && !_IOS_NEEDS_INSTALL) return;
  if (!IS_GROUP) return;
  btn.classList.remove("hidden");
  _updateNotifyBtn();
  _refreshPushHere();
}

// Whether THIS group's notifications are on for this browser. A browser has a
// single push subscription shared by every group it follows, so the
// subscription existing (or permission being granted) says nothing about this
// group — the server's per-group row does. null = not known yet.
let _pushOnHere = null;

async function _refreshPushHere() {
  try {
    if (!_swReg || !("PushManager" in window)) return;
    const existing = await _swReg.pushManager.getSubscription();
    if (!existing) { _pushOnHere = false; _updateNotifyBtn(); return; }
    const r = await fetch(`/api/v1/web/group/${URL_TOKEN}/push-status`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ endpoint: existing.endpoint }),
      signal: AbortSignal.timeout(5000),
    });
    if (r.ok) { _pushOnHere = !!(await r.json()).subscribed; _updateNotifyBtn(); }
  } catch (_) {}
}

function _updateNotifyBtn() {
  const btn = $("notify-btn");
  if (!btn) return;
  // iOS Safari outside the home screen has no Notification global at all.
  const perm = typeof Notification !== "undefined" ? Notification.permission : "default";
  if (perm === "denied") {
    btn.textContent = "🔕";
    btn.title = "Notifications blocked in browser settings";
    btn.classList.add("notify-blocked");
  } else if (perm === "granted" && _pushOnHere) {
    btn.textContent = "🔔";
    btn.title = "Notifications ON for this group — tap to turn off";
    btn.classList.add("notify-on");
  } else {
    btn.textContent = "🔔";
    btn.title = "Get notified when this group opens a rollcall";
    btn.classList.remove("notify-on", "notify-blocked");
  }
}

window.toggleNotifications = async function() {
  if (_IOS_NEEDS_INSTALL && !("PushManager" in window)) {
    _iosInstallHelp("Notifications need RollCall on your home screen. ");
    return;
  }
  if (!_swReg || !("PushManager" in window)) { toast("Notifications not available on this browser"); return; }
  const perm = Notification.permission;

  if (perm === "denied") {
    toast("Notifications are blocked — enable them in browser settings", 4000);
    return;
  }

  const existing = await _swReg.pushManager.getSubscription();

  if (existing && _pushOnHere) {
    // Turn off THIS group only. The browser-level subscription stays: other
    // groups this browser follows share it, and calling existing.unsubscribe()
    // here used to silently switch all of them off too.
    try {
      const r = await fetch(`/api/v1/web/group/${URL_TOKEN}/push-unsubscribe`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ endpoint: existing.endpoint }),
        signal: AbortSignal.timeout(5000),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      _pushOnHere = false;
      toast("Notifications turned off for this group");
      _updateNotifyBtn();
    } catch (e) { toast("Could not unsubscribe: " + e.message, 3000); }
    return;
  }

  // Subscribe this group — reusing the browser's subscription if it has one.
  try {
    let sub = existing;
    if (!sub) {
      const keyResp = await fetch("/api/v1/web/vapid-public-key", { signal: AbortSignal.timeout(5000) });
      const { public_key } = await keyResp.json();
      sub = await _swReg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: _urlB64ToUint8Array(public_key),
      });
    }
    const j = sub.toJSON();
    const r = await fetch(`/api/v1/web/group/${URL_TOKEN}/push-subscribe`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        endpoint: j.endpoint,
        keys: { p256dh: j.keys.p256dh, auth: j.keys.auth },
        ...(_idToken?{id_token:_idToken}:(currentName?{guest_name:currentName}:{})),
      }),
      signal: AbortSignal.timeout(5000),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    _pushOnHere = true;
    toast((_idToken||currentName)
      ?"🔔 You'll be notified when a rollcall opens, and when you get a spot off the waitlist."
      :"🔔 You'll be notified when this group opens a rollcall! Add your name to hear about your own spot too.", 4000);
    _updateNotifyBtn();
  } catch (e) {
    if (e.name === "NotAllowedError") {
      toast("Notification permission denied", 3000);
    } else {
      toast("Could not enable notifications: " + e.message, 4000);
    }
    _updateNotifyBtn();
  }
};

// ── PWA install prompt ─────────────────────────────────────────────────────
let _installPrompt = null;

// Whether Telegram actually launched this page as its Mini App. NOT `if(tg)`:
// telegram-web-app.js is loaded on every page and defines Telegram.WebApp in
// any browser, so `tg` is truthy for every visitor — that test hid the ⬇
// Install button and the 🔔 bell from everyone. TG_USER and initData are only
// set inside Telegram. Function declarations, not consts, so the account menu
// can call them however early it renders.
function _inTelegramApp(){
  return !!(TG_USER||(tg&&tg.initData));
}

// Whether to offer installing at all: not inside the installed app, and not in
// Telegram's Mini App.
function _canOfferInstall(){
  if(_inTelegramApp())return false;
  return !(window.navigator.standalone===true||
    (window.matchMedia&&window.matchMedia("(display-mode: standalone)").matches));
}

function _showInstallBtn(){
  if(!_canOfferInstall())return;
  document.querySelectorAll(".brand-install-btn").forEach(b=>b.classList.remove("hidden"));
}
function _hideInstallBtn(){
  document.querySelectorAll(".brand-install-btn").forEach(b=>b.classList.add("hidden"));
}

// iOS never fires beforeinstallprompt, so the button would never appear there;
// show it and let triggerInstall explain the Share-sheet route instead.
if(_IOS_NEEDS_INSTALL)_showInstallBtn();

window.addEventListener("beforeinstallprompt", e => {
  e.preventDefault();
  _installPrompt = e;
  _showInstallBtn();
  // The sheet may already be open with the manual steps (a ?install=1 scan
  // opens it on arrival, often before Chrome decides) — swap in the button.
  if(!$("install-modal").classList.contains("hidden"))_renderInstallSheet();
});

window.addEventListener("appinstalled", () => {
  _installPrompt = null;
  _hideInstallBtn();
  closeInstallHelp();
  toast("✅ RollCall installed! Open it from your home screen.", 4000);
});

window.triggerInstall = async function(){
  if(!_installPrompt){
    _showInstallSheet();
    return;
  }
  // A prompt event is single-use — prompt() a second time throws — so drop it
  // whatever the answer. After "Not now" the button falls back to the manual
  // steps until the browser offers a fresh one.
  const ev=_installPrompt;
  _installPrompt = null;
  ev.prompt();
  const{outcome} = await ev.userChoice;
  if(outcome === "accepted"){
    _hideInstallBtn();
    closeInstallHelp();
  }else if(!$("install-modal").classList.contains("hidden")){
    _renderInstallSheet();
  }
};

// Which instructions apply. In-app browsers (a link tapped inside Telegram,
// WhatsApp, Instagram…) cannot install anything, so they get "open in your
// browser" rather than steps that lead to a menu item that isn't there. On
// iOS every real browser carries a Safari/ token; a bare WKWebView doesn't.
function _installPlatform(){
  const ua=navigator.userAgent||"";
  const ios=_IS_IOS, android=/Android/i.test(ua);
  if(/FBAN|FBAV|Instagram|Line\/|WhatsApp|Telegram|Snapchat|; wv\)/i.test(ua)||(ios&&!/Safari\//.test(ua)))
    return "inapp";
  return ios?"ios":android?"android":"desktop";
}

function _installPageUrl(){
  return location.origin+location.pathname;
}

function _renderInstallSheet(){
  const body=$("install-body");
  if(!body)return;
  const copyBtn=`<button class="btn inst-alt" data-on-click="copyInstallLink">🔗 Copy link</button>`;
  if(_installPrompt){
    body.innerHTML=`<p class="inst-lead">One tap — your browser installs RollCall like any other app.</p>
      <button class="btn btn-primary inst-go" data-on-click="triggerInstall">📲 Install RollCall</button>`;
    return;
  }
  const plat=_installPlatform();
  if(plat==="ios"){
    body.innerHTML=`<ol class="inst-steps">
        <li>Tap <b>Share</b> ⬆︎ — at the bottom of the screen in Safari, or next to the address bar.</li>
        <li>Scroll and tap <b>Add to Home Screen</b> ➕.</li>
        <li>Tap <b>Add</b>, then open RollCall from your home screen.</li>
      </ol>
      <p class="inst-note">Don't see <b>Add to Home Screen</b>? Open this page in Safari first — copy the link and paste it there.</p>
      ${copyBtn}`;
  }else if(plat==="android"){
    body.innerHTML=`<ol class="inst-steps">
        <li>Tap the browser menu <b>⋮</b> (top right).</li>
        <li>Tap <b>Install app</b> or <b>Add to Home screen</b>.</li>
        <li>Confirm, then open RollCall from your home screen or app drawer.</li>
      </ol>
      <p class="inst-note">No install option in the menu? Choose <b>Open in Chrome</b> first, or copy the link into Chrome.</p>
      ${copyBtn}`;
  }else if(plat==="inapp"){
    body.innerHTML=`<p class="inst-lead">This page is open inside another app, which can't install apps.</p>
      <ol class="inst-steps">
        <li>Tap the <b>⋮</b> or <b>…</b> menu and choose <b>Open in browser</b> (Chrome or Safari).</li>
        <li>Then use <b>📲 Install app</b> from the account menu there.</li>
      </ol>
      <p class="inst-note">No such option? Copy the link and paste it into Chrome or Safari.</p>
      ${copyBtn}`;
  }else{
    const q=IS_GROUP&&URL_TOKEN?`?group=${encodeURIComponent(URL_TOKEN)}`:"";
    body.innerHTML=`<p class="inst-lead">Scan with your phone's camera — the page opens there with the install steps for that phone.</p>
      <img class="inst-qr" src="/api/v1/web/install-qr${q}" alt="QR code for this page" width="200" height="200"/>
      <p class="inst-note">To install on this computer instead, use the install icon in Chrome or Edge's address bar.</p>
      ${copyBtn}`;
  }
}

function _showInstallSheet(){
  _renderInstallSheet();
  $("install-modal").classList.remove("hidden");
  document.body.classList.add("modal-open");
}

// Account menu / home screen entry. With the browser's own prompt available,
// the click IS the user gesture prompt() requires, so skip straight to it.
window.openInstallHelp=function(){
  if(_installPrompt){triggerInstall();return;}
  _showInstallSheet();
};

window.closeInstallHelp=function(){
  const m=$("install-modal");
  if(!m||m.classList.contains("hidden"))return;
  m.classList.add("hidden");
  if(!_signinHome)document.body.classList.remove("modal-open");
};

// ── What's new (services/release_notes.web_payload) ─────────────────────
// The live version in the footer; tapping it shows the same notes as
// /version. A dot marks a version this browser hasn't opened yet.
let _release=null;
function _releaseSeen(){try{return localStorage.getItem("rc_release_seen")||"";}catch(_){return "";}}
function _renderReleaseFoot(){
  const foot=$("app-foot"),btn=$("app-foot-btn");
  if(!foot||!btn||!_release||!_release.available){if(foot)foot.classList.add("hidden");return;}
  const fresh=_releaseSeen()!==_release.version;
  btn.innerHTML=`RollCall v${esc(_release.version)} · What's new${fresh?' <span class="app-foot-new" aria-label="new"></span>':""}`;
  foot.classList.remove("hidden");
}
async function _loadRelease(){
  try{
    const res=await fetch("/api/v1/web/release",{signal:AbortSignal.timeout(8000)});
    if(!res.ok)return;
    _release=await res.json();
    if(_release&&_release.available)_setAppVersion(_release.version);
    _renderReleaseFoot();
  }catch(_){}
}
window.openReleaseNotes=function(){
  if(!_release||!_release.available)return;
  $("release-body").textContent=_release.text||"";
  $("release-modal").classList.remove("hidden");
  document.body.classList.add("modal-open");
  try{localStorage.setItem("rc_release_seen",_release.version);}catch(_){}
  _renderReleaseFoot();
};
window.closeReleaseNotes=function(){
  const m=$("release-modal");
  if(!m||m.classList.contains("hidden"))return;
  m.classList.add("hidden");
  if(!_signinHome)document.body.classList.remove("modal-open");
};
_loadRelease();

window.copyInstallLink=async function(){
  try{
    await navigator.clipboard.writeText(_installPageUrl());
    toast("🔗 Link copied — paste it into Chrome or Safari",3500);
  }catch(_){
    window.prompt("Copy this link:",_installPageUrl());
  }
};

// ?install=1 — the /app QR code. Opens the sheet on arrival, then drops the
// parameter so a reload or a bookmark doesn't keep reopening it. No prompt()
// here: without a tap there is no user gesture, so the sheet's button does it.
(function(){
  try{
    const p=new URLSearchParams(location.search);
    if(p.get("install")!=="1")return;
    p.delete("install");
    const qs=p.toString();
    history.replaceState(history.state,"",location.pathname+(qs?"?"+qs:"")+location.hash);
    if(_canOfferInstall())setTimeout(_showInstallSheet,400);
  }catch(_){}
})();

// ── Recent groups (localStorage) ───────────────────────────────────────────
const LS_GROUPS="rc_groups";

function _loadGroups(){
  try{return JSON.parse(localStorage.getItem(LS_GROUPS)||"[]");}catch(_){return[];}
}
function _saveGroup(token,name){
  const groups=_loadGroups().filter(g=>g.token!==token);
  groups.unshift({token,name:name||"Group",last_visit:Date.now()});
  localStorage.setItem(LS_GROUPS,JSON.stringify(groups.slice(0,10)));
}
// Home screen ✕: forget the group, then redraw the list.
function removeGroupAndRender(token){_removeGroup(token);renderHomeScreen();}
function _removeGroup(token){
  localStorage.setItem(LS_GROUPS,JSON.stringify(_loadGroups().filter(g=>g.token!==token)));
}

// ── Home screen (no URL token) ────────────────────────────────────────────
function renderHomeScreen(){
  const hs=document.getElementById("home-screen");
  if(!hs)return;
  hs.classList.remove("hidden");
  document.getElementById("app").classList.add("hidden");
  // The home screen had no account control and no theme toggle at all — you
  // couldn't see who you were signed in as, sign out, or switch to dark mode
  // without first opening a group. Move the one account chip into this
  // header rather than cloning it, so there is still exactly one #acct-wrap
  // in the document and the menu keeps working from either screen.
  const acct=document.getElementById("acct-wrap");
  const homeActions=document.getElementById("home-brand-actions");
  if(acct&&homeActions&&acct.parentElement!==homeActions){
    closeAcctMenu();
    homeActions.appendChild(acct);
  }
  renderAcctControl();
  const hi=document.getElementById("home-install");
  if(hi)hi.classList.toggle("hidden",!_canOfferInstall());
  const container=document.getElementById("home-groups");
  if(!container)return;

  // Two sources, deliberately merged. localStorage remembers every group whose
  // link you opened on THIS device; the server knows every group you've
  // actually voted in, on any device. Recents alone are empty on a fresh
  // install — which is precisely how this screen is reached from Telegram's
  // menu button, where there is no chat context and nothing has been visited
  // yet. The old Mini App used the server list for exactly that reason.
  const byToken=new Map();
  _loadGroups().forEach(g=>{
    if(g&&g.token)byToken.set(g.token,{token:g.token,name:g.name,last_visit:g.last_visit,local:true});
  });
  (_homeServerGroups||[]).forEach(g=>{
    const t=g.group_web_token;
    if(!t)return;
    const prev=byToken.get(t)||{token:t};
    byToken.set(t,{...prev,name:g.group_name||prev.name||"Group",
                   live:!!g.has_active_rollcall,server:true});
  });
  // Somewhere with a vote open first, then the rest by name.
  const groups=[...byToken.values()].sort((a,b)=>
    (b.live?1:0)-(a.live?1:0)||String(a.name||"").localeCompare(String(b.name||"")));

  if(!groups.length){
    container.innerHTML=_homeGroupsLoading
      ?'<p style="color:var(--sub);font-size:.85rem">Loading your groups…</p>'
      :(_idToken
        ?'<p style="color:var(--sub);font-size:.85rem">No groups yet. Open the link your organiser shared and it\'ll appear here — or create your own below.</p>'
        :`<div class="home-welcome">
            <div style="font-weight:700;font-size:1rem;margin-bottom:4px">👋 Welcome to RollCall</div>
            <div style="color:var(--sub);font-size:.85rem;margin-bottom:10px">Got a link from your organiser? Just open it. Running a group? Sign in with Telegram or your email — your groups show up here.</div>
            <button class="btn btn-primary" style="padding:9px 16px" data-on-click="openSignIn">Sign in</button>
          </div>`);
    return;
  }
  container.innerHTML=groups.map(g=>{
    // Only device-local entries get a ✕: removing one is forgetting a visit,
    // and there is nothing to forget about a group the server vouches for —
    // it would reappear on the next load and look broken.
    const sub=g.live?'<span style="color:var(--in,#16a34a)">● Rollcall open</span>'
      :(g.last_visit?new Date(g.last_visit).toLocaleDateString():"");
    return `
    <div style="display:flex;align-items:center;justify-content:space-between;padding:12px 0;border-bottom:1px solid var(--border)">
      <div style="min-width:0">
        <div style="font-weight:600;font-size:.95rem">${esc(g.name)}</div>
        <div style="font-size:.75rem;color:var(--sub)">${sub}</div>
      </div>
      <div style="display:flex;gap:8px;flex-shrink:0">
        <button class="btn btn-primary" style="padding:8px 14px;font-size:.85rem" data-on-click="navTo" data-args="${rcArgs('/web/group/'+g.token)}">Open</button>
        ${g.server?"":`<button class="btn" style="padding:8px 10px;font-size:.85rem;background:var(--border);color:var(--sub);border-radius:8px" data-on-click="removeGroupAndRender" data-args="${rcArgs(g.token)}">✕</button>`}
      </div>
    </div>`;
  }).join("");
}

// Groups the server knows this user votes in — same source the standalone
// Mini App used for its group picker.
let _homeServerGroups=null,_homeGroupsLoading=false;

async function _loadHomeGroups(){
  if(!_idToken)return;
  _homeGroupsLoading=true;
  renderHomeScreen();
  try{
    const res=await fetch("/api/v1/portal/groups",
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(res.ok){
      const d=await res.json();
      _homeServerGroups=(d.groups||[]).filter(g=>g.group_web_token);
    }
  }catch(_){/* recents still render — this is an enrichment, not the list */}
  _homeGroupsLoading=false;
  renderHomeScreen();
  _loadOwnerUsage();
  _loadOwnerGifs();
}

// App owner only (services/app_usage.can_see): every group's use of the app
// side by side. Anyone else gets 403 and the section stays hidden.
async function _loadOwnerUsage(){
  const box=document.getElementById("home-owner-usage");
  if(!box||!_idToken)return;
  try{
    const res=await fetch("/api/v1/web/owner/app-usage",
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok){box.classList.add("hidden");return;}
    box.innerHTML=_ownerUsageHtml(await res.json());
    box.classList.remove("hidden");
  }catch(_){box.classList.add("hidden");}
}

// App owner only (services/tag_gifs): ONE list of GIFs; every group's post
// after the game review (late players and no-shows alike) rides on one of
// the switched-on GIFs, picked at random. Same list as /gifs in Telegram.
async function _ownerGifsFetch(path,opts={}){
  const res=await fetch(`/api/v1/web/owner/gifs${path}`,{...opts,
    headers:{"X-Identity-Token":_idToken||"","Content-Type":"application/json"},signal:AbortSignal.timeout(15000)});
  const d=await res.json().catch(()=>({}));
  if(!res.ok)throw new Error(d.detail||"Request failed");
  return d;
}
async function _loadOwnerGifs(){
  const box=document.getElementById("home-owner-gifs");
  if(!box||!_idToken)return;
  try{box.innerHTML=_ownerGifsHtml(await _ownerGifsFetch(""));box.classList.remove("hidden");}
  catch(_){box.classList.add("hidden");}
}
function _ownerGifsHtml(d){
  const gifs=d.gifs||[];
  const on=gifs.filter(g=>g.on).length;
  const items=gifs.map(g=>`<div class="og-row${g.on?"":" og-off"}">
      <span class="og-name">${g.url?`<a href="${esc(g.url)}" target="_blank" rel="noopener noreferrer">${esc(g.name)}</a>`:esc(g.name)}</span>
      <button class="btn btn-secondary og-btn" data-on-click="ownerGifOn" data-args="${rcArgs(g.id,!g.on)}">${g.on?"⏸ Off":"▶ On"}</button>
      <button class="btn btn-secondary og-btn" data-on-click="ownerGifRemove" data-args="${rcArgs(g.id,g.name)}" aria-label="Remove ${esc(g.name)}">🗑</button>
    </div>`).join("");
  return `<h2 style="font-size:1.1rem;font-weight:700;margin-bottom:4px">🎞 Tag-post GIFs</h2>
    <div class="rt-note">🔒 Only you can change these. Every group's post after the game review — late players and no-shows alike — shows one of the switched-on GIFs, picked at random. None on → plain text.</div>
    <div class="og-kind"><div class="og-kind-hdr">GIFs <span class="og-count">${on} on of ${gifs.length}</span></div>${items||'<div class="vp-summary">None yet.</div>'}</div>
    <div class="og-add">
      <input id="og-url" type="url" inputmode="url" placeholder="https://… .gif link" aria-label="GIF link"/>
      <input id="og-label" type="text" maxlength="60" placeholder="Name (optional)" aria-label="Name"/>
      <button class="btn btn-primary" data-on-click="ownerGifAdd">➕ Add</button>
      <div class="rt-note">Telegram shows it to you in your chat with the bot first — a link it can't use isn't added. Or send the GIF to the bot.</div>
    </div>`;
}
window.ownerGifAdd=async function(){
  const url=(document.getElementById("og-url")?.value||"").trim();
  const label=(document.getElementById("og-label")?.value||"").trim();
  if(!url){toast("Paste the GIF's https:// link.",2500);return;}
  try{
    await _ownerGifsFetch("",{method:"POST",body:JSON.stringify({url,label})});
    toast("✅ Added",2000);await _loadOwnerGifs();
  }catch(e){toast(e.message,4500);}
};
window.ownerGifOn=async function(id,on){
  try{await _ownerGifsFetch(`/${id}/on`,{method:"POST",body:JSON.stringify({on:!!on})});await _loadOwnerGifs();}
  catch(e){toast(e.message,4000);}
};
window.ownerGifRemove=async function(id,name){
  if(!await _confirmAction(`Remove ${name}?`))return;
  try{await _ownerGifsFetch(`/${id}`,{method:"DELETE"});toast("🗑 Removed",2000);await _loadOwnerGifs();}
  catch(e){toast(e.message,4000);}
};

function _ownerUsageHtml(d){
  const n=v=>Number(v||0).toLocaleString();
  const t=d.total||{};
  const groups=d.groups||[];
  const most=Math.max(1,...groups.map(g=>g.opens||0));
  const surf=g=>(g.surfaces||[]).filter(s=>s.opens).map(s=>`${esc(s.label)} ${n(s.opens)}`).join(" · ");
  const rows=groups.map(g=>`<div class="au-row au-owner-row">
      <span class="au-name">${esc(g.name)}</span>
      <span class="au-bar"><span style="width:${Math.max(4,Math.round(100*(g.opens||0)/most))}%"></span></span>
      <span class="au-num">${n(g.opens)} opens · ${n(g.signed_in_people)} signed in${g.all_votes?` · ${n(g.web_vote_share)}% web votes`:""}</span>
      ${surf(g)?`<span class="au-sub">${surf(g)}</span>`:""}
    </div>`).join("");
  return `<h2 style="font-size:1.1rem;font-weight:700;margin-bottom:4px">📱 App usage — all groups</h2>
    <div class="rt-note">🔒 Only you see this, as the app owner. Last ${n(d.days)} days.</div>
    <div class="vp-summary">${n(d.groups_using)} group${d.groups_using===1?"":"s"} used the app · ${n(t.opens)} opens · 👤 ${n(t.signed_in_people)} unique people signed in${t.guest_visits?` · ${n(t.guest_visits)} visits not signed in`:""}</div>
    ${t.all_votes?`<div class="vp-summary">🗳 ${n(t.web_votes)} of ${n(t.all_votes)} votes cast on the web (${n(t.web_vote_share)}%)</div>`:""}
    ${rows?`<div class="au-list">${rows}</div>`:'<div class="vp-summary">No group has opened the app yet.</div>'}`;
}

// The home screen is the Mini App's landing page: Telegram's menu button
// opens the app with no chat context, so "which group?" is the first
// question. Authenticate from initData (no sign-in needed inside Telegram),
// then fill the list from the server.
async function _bootHome(){
  if(tg&&tg.initData&&!_idToken){try{await _miniappAuth();}catch(_){}}
  await _loadHomeGroups();
}

window.homeOpenLink=function(){
  const val=(document.getElementById("home-link-input")?.value||"").trim();
  if(!val){return;}
  // Accept full URL or just the token
  const m=val.match(/\/web\/group\/([a-f0-9]+)/);
  if(m){window.location.href=`/web/group/${m[1]}`;return;}
  // Try as a bare token
  if(/^[a-f0-9]{24,}$/.test(val)){window.location.href=`/web/group/${val}`;return;}
  toast("That doesn't look like a valid group link.",3500);
};

// ── Web admin check + start rollcall ─────────────────────────────────────
let _isWebAdmin=false;

// Admin controls appearing only sometimes was reported as "I log in and don't
// see the options, then later I do". It had two independent causes, both of
// which ended in a silent `return` that left the admin card hidden with no
// indication anything had gone wrong:
//
//   1. RACE — opening the page from a /weblogin link sets _idToken inside an
//      async redemption (_weblogInRedeemPromise). The initial call here fired
//      first, hit `!_idToken`, gave up, and never retried; only the
//      Telegram-verify path re-invoked it. Reloading "fixed" it, which is
//      exactly what made it look random.
//   2. TIMEOUT — in a group locked down with /set_admins, admin-status makes a
//      live bot.get_chat_member round-trip to Telegram. A 5s abort against a
//      slow Telegram, or any non-2xx, was swallowed by `catch(_){}`.
//
// So: wait for a pending redemption, retry transient failures, and never fail
// silently — an unknown result now says so instead of rendering as "not admin".
async function _checkWebAdmin(){
  if(!IS_GROUP)return;
  // Which group you are looking at is not an admin question, so the switcher
  // must not ride on the admin answer. It used to be loaded from
  // _applyAdminStatus, which only runs when the check SUCCEEDS — so with
  // Telegram unreachable the whole header switcher quietly vanished, on top
  // of admin controls already being hidden.
  _loadHeaderGroups().catch(()=>{});
  // 1. A /weblogin redemption may still be in flight and is what sets _idToken.
  if(!_idToken&&_weblogInRedeemPromise){
    try{await _weblogInRedeemPromise;}catch(_){}
  }
  if(!_idToken){_setAdminCheckFailed("signed-out");return;}

  // 2. Telegram round-trips can be slow; retry rather than hide the UI on one
  //    unlucky request. Delays are short because this gates visible controls.
  let lastErr=null;
  for(const delay of [0,600,1800]){
    if(delay)await new Promise(r=>setTimeout(r,delay));
    try{
      const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/admin-status`,
        {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(12000)});
      if(!res.ok){
        // 401/403 are real answers ("you are not an admin"), not failures to retry.
        if(res.status>=400&&res.status<500){_applyAdminStatus(false);return;}
        lastErr=new Error(`HTTP ${res.status}`);
        continue;
      }
      const d=await res.json();
      if(d.signed_in===false){_signInEnded();return;}
      _applyAdminStatus(!!d.is_admin);
      return;
    }catch(e){lastErr=e;}
  }
  console.warn("admin-status check failed after retries:",lastErr&&lastErr.message);
  _setAdminCheckFailed("error");
}

function _applyAdminStatus(isAdmin){
  _isWebAdmin=isAdmin;
  _renderMembership();
  const card=document.getElementById("admin-card");
  if(card)card.classList.toggle("hidden",!_isWebAdmin);
  const warn=document.getElementById("admin-check-warning");
  if(warn)warn.classList.add("hidden");
  // The server gave a real answer, so neither "couldn't check" nor "signed
  // out" applies any more — clear both, including after a mid-page sign-in.
  const note=document.getElementById("admin-signedout-note");
  if(note)note.classList.add("hidden");
  // The header Admin button is the discoverable entry point; it only exists
  // for actual admins.
  const navBtn=document.getElementById("admin-nav-btn");
  if(navBtn)navBtn.classList.toggle("hidden",!_isWebAdmin);
  if(_isWebAdmin){_syncShhToggle();_syncGroupSettingsCard();_syncTimezoneDisplay();_loadWeblogInMembers();renderLists();}
  if(activeRcData)renderTeams(activeRcData);
  _syncAdminRcControls();
  _syncViewTabs();
  _peekGhostReview().catch(()=>{});
  _peekMergeQueue().catch(()=>{});
  // The empty state offers "＋ New Rollcall" to admins, and admin status
  // usually lands after it was first rendered.
  if(!activeRcData)renderEmptyState();
  renderAcctControl();
  loadDuesSection().catch(()=>{});
}

// Opens (or closes) the admin panel from the header. The panel starts
// collapsed: it's long, and for a page whose main job is voting it shouldn't
// push the rollcall off screen just because you happen to be an admin.
// Admin is a top-level view now, so "open the admin panel" is just
// navigation. Kept under its old name because the header button and the
// account menu both call it, and both mean the same thing: take me there.
window.toggleAdminPanel=function(){
  if(_view==="admin"){showView("rollcall");return;}
  showView("admin");
};

// Admin controls are hidden — but WHY matters, and the three reasons are not
// interchangeable:
//   "signed-out" no identity token on this device. No request is ever sent, so
//               nothing appears in the server logs either; the UI is the only
//               place this can possibly be surfaced. A group owner hitting
//               this saw an ordinary member view and had no way to tell.
//   "error"     the check ran and genuinely failed (5xx / network). Offer a retry.
//   "not-admin" the server answered, and the answer is no. Say nothing — this
//               is the normal case for most members.
function _setAdminCheckFailed(reason){
  _isWebAdmin=false;
  _syncAdminRcControls();
  const card=document.getElementById("admin-card");
  if(card)card.classList.add("hidden");
  const warn=document.getElementById("admin-check-warning");
  if(warn)warn.classList.toggle("hidden",reason!=="error");
  const note=document.getElementById("admin-signedout-note");
  if(note)note.classList.toggle("hidden",reason!=="signed-out");
  const navBtn=document.getElementById("admin-nav-btn");
  if(navBtn){navBtn.classList.add("hidden");navBtn.classList.remove("active");}
  _syncViewTabs();
  _syncAdminTodo();
  if(!activeRcData)renderEmptyState();
  renderAcctControl();
  loadDuesSection().catch(()=>{});
}

window.retryAdminCheck=function(){
  const warn=document.getElementById("admin-check-warning");
  if(warn)warn.classList.add("hidden");
  _checkWebAdmin().catch(()=>{});
};

function _voteNoticesMode(){
  if(!groupData||!groupData.shh_mode)return "each";
  return (groupData.vote_digest_hours||0)>0?"bundled":"silent";
}

function _syncShhToggle(){
  if(!groupData)return;
  const sel=document.getElementById("vote-notices-select");
  const mode=_voteNoticesMode();
  if(sel)sel.value=mode;
  const row=document.getElementById("vote-digest-hours-row");
  if(row)row.classList.toggle("hidden",mode!=="bundled");
  const hrs=document.getElementById("vote-digest-hours");
  if(hrs)hrs.value=groupData.vote_digest_hours||6;
  const wx=document.getElementById("weather-toggle");
  if(wx)wx.checked=!!groupData.weather_alerts;
  const lt=document.getElementById("late-tags-toggle");
  if(lt)lt.checked=!!groupData.late_tagging;
  const act=document.getElementById("activity-select");
  if(act)act.value=groupData.activity||(groupData.teams_enabled?(groupData.sport||"game"):"event");
  const bm=document.getElementById("buzz-mute-select");
  if(bm){
    const v=String(groupData.buzz_mute_after??3);
    if(![...bm.options].some(o=>o.value===v))bm.insertAdjacentHTML("beforeend",`<option value="${esc(v)}">${esc(v)}</option>`);
    bm.value=v;
  }
  _loadBuzzMuted();
}

// Members skipped by buzzes (services/buzz_mute) — same list as /buzz_mute.
async function _loadBuzzMuted(){
  const box=document.getElementById("buzz-muted-list");
  if(!box||!_idToken||!_isWebAdmin)return;
  try{
    const r=await fetch(`${API_GROUP}/buzz-muted`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!r.ok)return;
    const d=await r.json();
    box.innerHTML=d.muted.length
      ?"Skipped now: "+d.muted.map(m=>`${esc(m.name)} (${m.unanswered}) <button class="id-change" style="color:var(--accent)" data-on-click="buzzUnmute" data-args="${rcArgs(m.user_id,m.name)}">unmute</button>`).join(" · ")
      :(d.after?"Skipped now: nobody":"");
  }catch(_){}
}
window.buzzUnmute=async function(userId,name){
  try{
    const r=await fetch(`${API_GROUP}/buzz-muted/unmute`,{method:"POST",
      headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
      body:JSON.stringify({user_id:userId}),signal:AbortSignal.timeout(8000)});
    if(!r.ok)throw new Error((await r.json().catch(()=>({}))).detail||"Failed");
    toast(`🔔 ${name} will be pinged again`,2500);_loadBuzzMuted();
  }catch(e){toast(e.message,4000);}
};
window.setBuzzMute=async function(value){
  const n=parseInt(value,10)||0;
  const prev=groupData?groupData.buzz_mute_after:3;
  const ok=await _patchGroupSetting({buzz_mute_after:n},()=>{
    const sel=document.getElementById("buzz-mute-select");if(sel)sel.value=String(prev??3);
  });
  if(ok){if(groupData)groupData.buzz_mute_after=n;toast(n?`🔕 Skip after ${n} unanswered buzzes`:"🔔 Everyone is pinged",2500);_loadBuzzMuted();}
};

// Nothing running. Rather than one grey sentence in an otherwise blank
// column, answer what the visitor came to find out — when is the next one,
// and what can I do now — and give the two roles their own next step: an
// admin can start one, a member can ask to be told when someone does.
function renderEmptyState(){
  const sub=document.getElementById("es-sub");
  const next=document.getElementById("es-next");
  const acts=document.getElementById("es-actions");
  if(!sub||!next||!acts)return;

  const upcoming=(groupData&&groupData.upcoming)||[];
  const soonest=upcoming.filter(u=>u&&_upcomingEffectiveDate(u))
    .sort((a,b)=>_upcomingEffectiveDate(a)-_upcomingEffectiveDate(b))[0];

  if(soonest){
    const when=_upcomingEffectiveDate(soonest).toLocaleString(undefined,{weekday:"short",month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"});
    sub.textContent="Nothing to vote on yet — the next one is already scheduled.";
    next.innerHTML=`<span class="es-next-lbl">Next</span> <span>${esc(soonest.display_title||soonest.title||soonest.name||"Rollcall")}</span> <span class="es-next-lbl">·</span> <span>${esc(when)}</span>`;
    next.classList.remove("hidden");
  }else{
    sub.textContent=_isWebAdmin
      ?"Start one and the group gets the panel straight away."
      :"Nobody has opened one yet. You'll see it here the moment they do.";
    next.classList.add("hidden");
  }

  let html="";
  if(_isWebAdmin){
    html+=`<button class="btn btn-primary" data-on-click="openNewRollcallModal">＋ New Rollcall</button>`;
    html+=`<button class="btn btn-secondary" data-on-click="inviteToGroup">🔗 Invite people</button>`;
    html+=`<button class="btn btn-secondary" data-on-click="showView" data-args="${rcArgs("admin")}">⚙ Admin controls</button>`;
  }else if(_pushSupported()){
    html+=`<button class="btn btn-primary" data-on-click="toggleNotifications">🔔 Notify me when one opens</button>`;
  }
  acts.innerHTML=html;
}

// Push is only worth offering where it can actually work.
function _pushSupported(){
  return typeof Notification!=="undefined"&&"serviceWorker" in navigator&&!!_swReg;
}

// ── Top-level views ───────────────────────────────────────────────────────
// Rollcall / Stats / Dues / Admin. One on screen at a time; the tab bar is
// the only navigation. Replaces a single scroll that put every feature on
// every visitor's screen at once and pushed the admin panel to the bottom of
// a sidebar.
const VIEWS=["rollcall","stats","dues","admin"];
let _view="rollcall";

window.showView=function(name){
  if(!VIEWS.includes(name))return;
  // Tabs for surfaces you don't have are hidden, so asking for one by other
  // means (the header Admin button, a stale call) shouldn't strand you on a
  // blank panel.
  const tab=document.getElementById(`vn-${name}`);
  if(tab&&tab.classList.contains("hidden")){
    toast(name==="admin"
      ?(_idToken?"You're not an admin of this group":"Sign in to manage this group")
      :"Not available for this group",3000);
    return;
  }
  _view=name;
  VIEWS.forEach(v=>{
    const sec=document.getElementById(`view-${v}`);
    if(sec)sec.classList.toggle("active",v===name);
    const t=document.getElementById(`vn-${v}`);
    if(t){t.classList.toggle("active",v===name);t.setAttribute("aria-selected",String(v===name));}
  });
  const navBtn=document.getElementById("admin-nav-btn");
  if(navBtn)navBtn.classList.toggle("active",name==="admin");
  // A view swap is a page change as far as the reader is concerned.
  window.scrollTo({top:0,behavior:"smooth"});
  if(name==="admin")_showAdminLevel(null);
  if(name==="stats"&&IS_GROUP){loadWebStats();loadMyRecap().catch(()=>{});}
};

// Tabs appear as their surface becomes real: Dues once the group has it on
// (an admin sees it before that too: it is where they turn it on),
// Admin once the server has confirmed you are one.
function _syncViewTabs(){
  const duesTab=document.getElementById("vn-dues");
  if(duesTab)duesTab.classList.toggle("hidden",!(groupData&&(groupData.dues_enabled||_isWebAdmin)));
  const adminTab=document.getElementById("vn-admin");
  if(adminTab)adminTab.classList.toggle("hidden",!_isWebAdmin);
  // Don't leave someone stranded on a view that just disappeared (signing
  // out is the obvious way to get here).
  const cur=document.getElementById(`vn-${_view}`);
  if(cur&&cur.classList.contains("hidden"))showView("rollcall");
}

// The two admin controls that only make sense while a rollcall is open. Both
// used to be set from renderRollcall() alone, which runs BEFORE the
// admin-status round-trip finishes on a cold load — so a real admin saw no
// End button until the next poll happened to re-render. Driven from both
// sides now: whichever of the two facts (is-admin, has-rollcall) lands last.
function _syncAdminRcControls(){
  const show=_isWebAdmin&&!!activeRcData;
  const endRow=document.getElementById("end-rc-row");
  if(endRow)endRow.style.display=show?"":"none";
  const addGuest=document.getElementById("add-guest");
  // Group pages only: the proxy-vote route is addressed by the group token.
  if(addGuest)addGuest.classList.toggle("hidden",!(show&&IS_GROUP));
}

// ── Admin menu: two levels, one panel at a time ───────────────────────────
// The card used to be a single flat scroll of every control at once. Now the
// card body shows a group picker + a menu, and opening an entry swaps in that
// entry's panel — so "which group am I editing" and "what can I do" are both
// answerable without scrolling the whole thing.
const ADMIN_SECTIONS={
  settings:{},
  access:{},
  templates:{load:()=>_ensureTemplatesLoaded()},
  scheduled:{load:()=>_ensureScheduledOnceLoaded()},
  merge:{load:()=>_ensureIdentityMergeLoaded()},
  rename:{load:()=>loadRenamePeople()},
  ghost:{load:()=>loadGhostReview()},
  admins:{load:()=>loadAdminsPanel()},
  joins:{load:()=>loadJoinRequests()},
  integrations:{load:()=>loadIntegrations()},
  health:{load:()=>loadHealthPanel()},
};

// ── Integrations: app keys + webhooks ─────────────────────────────────────
// A key's token and a webhook's secret are shown ONCE, when made; the server
// keeps only the key's hash. docs/API.md is what to hand the partner.
let _integ=null;
async function _integCall(path,opts={}){
  const res=await fetch(`${API_GROUP}/${path}`,{...opts,
    headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},signal:AbortSignal.timeout(10000)});
  const d=res.status===204?{}:await res.json().catch(()=>({}));
  if(!res.ok)throw new Error(d.detail||"Failed");
  return d;
}
async function loadIntegrations(){
  const body=document.getElementById("integrations-body");
  if(!body||!_idToken)return;
  body.innerHTML='<div class="sched-empty">Loading…</div>';
  try{_integ=await _integCall("integrations");renderIntegrations();}
  catch(e){body.innerHTML=`<div class="sched-empty">${esc(e.message)}</div>`;}
}

// ── Usage dashboard (services/api_usage): the same numbers /api_usage sends
// in Telegram, plus a daily chart. One series (requests/day) in the accent
// colour, so no legend; each bar's tooltip carries the day's details.
let _usageDays=7;
window.setUsageDays=function(d){_usageDays=d;loadUsage();};
async function loadUsage(){
  const el=document.getElementById("usage-body");
  if(!el)return;
  try{renderUsage(await _integCall(`integrations/usage?days=${_usageDays}`));}
  catch(e){el.innerHTML=`<div class="sched-empty">${esc(e.message)}</div>`;}
}
function _fmtN(n){return n>=10000?(n/1000).toFixed(n>=100000?0:1)+"k":String(n);}
function renderUsage(u){
  const el=document.getElementById("usage-body");
  if(!el)return;
  const t=u.totals||{};
  const chips=[1,7,30,90].map(d=>`<button class="usage-chip${d===u.days?" on":""}" aria-pressed="${d===u.days}" data-on-click="setUsageDays" data-args="${rcArgs(d)}">${d===1?"24h":d+"d"}</button>`).join("");
  const tile=(v,l,warn)=>`<div class="usage-tile${warn?" warn":""}"><div class="usage-v">${esc(v)}</div><div class="usage-l">${esc(l)}</div></div>`;
  const tiles=tile(_fmtN(t.requests||0),"requests")
    +tile(`${t.error_rate||0}%`,"errors",(t.error_rate||0)>=5)
    +tile(_fmtN(t.rate_limited||0),"rate-limited",(t.rate_limited||0)>0)
    +tile(t.requests?`${t.avg_ms} ms`:"—","avg response");
  const days=u.daily||[];
  const max=Math.max(1,...days.map(d=>d.requests));
  const bars=days.map(d=>{
    const h=d.requests?Math.max(3,Math.round(100*d.requests/max)):0;
    const tip=`${d.date}: ${d.requests} requests, ${d.errors} errors${d.rate_limited?`, ${d.rate_limited} rate-limited`:""}${d.requests?`, ${d.avg_ms} ms avg`:""}`;
    return `<div class="usage-bar" title="${esc(tip)}" aria-label="${esc(tip)}" role="img"><span style="height:${h}%"></span></div>`;
  }).join("");
  const axis=days.length?`<div class="usage-axis"><span>${esc(days[0].date.slice(5))}</span><span>${esc(days[days.length-1].date.slice(5))}</span></div>`:"";
  const chart=u.days>1?`<div class="usage-chart-t">Requests per day <span class="adm-row-s">· peak ${_fmtN(max)}</span></div>
      <div class="usage-chart">${bars}</div>${axis}`:"";
  const keys=(u.keys||[]).filter(k=>k.requests||k.status==="active");
  const keyRows=keys.length?`<table class="usage-tbl"><thead><tr><th>App key</th><th>Requests</th><th>Errors</th><th>Last used</th></tr></thead><tbody>${
      keys.map(k=>`<tr><td>${esc(k.partner||k.label||k.key_id)}${k.status!=="active"?` <span class="gr-tag">${esc(k.status)}</span>`:""}</td>
        <td>${_fmtN(k.requests)}</td><td>${k.requests?esc(k.error_rate+"%"):"—"}${k.rate_limited?` · ${k.rate_limited} limited`:""}</td>
        <td>${k.last_used_at?esc(String(k.last_used_at).slice(0,16)):"never"}</td></tr>`).join("")}</tbody></table>`
    :'<div class="sched-empty">No app keys yet — make one below.</div>';
  const routes=(u.top_routes||[]).slice(0,8);
  const routeRows=routes.length?`<div class="usage-chart-t">Busiest endpoints</div><table class="usage-tbl"><tbody>${
      routes.map(r=>`<tr><td class="usage-route">${esc(r.route)}</td><td>${_fmtN(r.requests)}</td><td>${esc(r.error_rate+"%")} err</td><td>${r.avg_ms} ms</td></tr>`).join("")}</tbody></table>`:"";
  const hooks=(u.webhooks||[]);
  const hookRows=hooks.length?`<div class="usage-chart-t">Webhook deliveries</div><table class="usage-tbl"><tbody>${
      hooks.map(w=>`<tr><td class="usage-route">${esc(w.url)}${w.active?"":' <span class="gr-tag">off</span>'}</td><td>✅ ${w.delivered}</td><td>${w.failed?"⚠️ "+w.failed+" failed":"0 failed"}</td><td>${w.pending?w.pending+" retrying":""}</td></tr>`).join("")}</tbody></table>`:"";
  el.innerHTML=`<div class="usage-hdr"><span class="adm-row-t">📊 Usage</span><span class="usage-chips" role="group" aria-label="Period">${chips}</span></div>
    <div class="usage-tiles">${tiles}</div>${chart}
    <div class="usage-chart-t">By key</div>${keyRows}${routeRows}${hookRows}
    <div class="adm-row-s" style="margin-top:6px">Times are UTC. Partners see their own key's numbers at <code>GET /api/v1/chats/{chat_id}/usage</code>; in Telegram, /api_usage.</div>`;
}
function renderIntegrations(once){
  const body=document.getElementById("integrations-body");
  if(!body||!_integ)return;
  const {keys=[],webhooks=[],events=[],scopes=[],you_are_owner=false}=_integ;
  const reveal=once?`<div class="adm-row" style="display:block;border:1.5px solid var(--accent);border-radius:10px;padding:10px">
      <div class="adm-row-t">${esc(once.title)}</div>
      <div class="adm-row-s">Copy it now — it won't be shown again.</div>
      <input readonly value="${esc(once.value)}" style="width:100%;margin-top:6px;font-family:monospace" data-on-click="selectAll" data-args='[{"$":"this"}]'/></div>`:"";
  const keyRows=keys.length?keys.map(k=>{
      const st=k.status||(k.revoked?"revoked":"active");
      const tags=`<span class="gr-tag">${esc(k.scopes.join(", "))}</span>`
        +(k.kind==="personal"?' <span class="gr-tag">/gentoken</span>':"")
        +(st!=="active"?` <span class="gr-tag">${esc(st)}</span>`:"")
        +(k.rotated_to?' <span class="gr-tag">rotated</span>':"");
      const terms=[k.partner,k.agreement_ref?"ref "+k.agreement_ref:"",k.contact].filter(Boolean).map(esc).join(" · ");
      const ips=(k.allowed_ips||[]).length?` · only from ${esc(k.allowed_ips.join(", "))}`:"";
      const used=k.last_used_at?"used "+esc(String(k.last_used_at).slice(0,10))+(k.last_used_ip?" from "+esc(k.last_used_ip):""):"never used";
      const btns=st!=="active"?"":
        (k.kind==="app"&&!k.rotated_to?`<button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem" data-on-click="rotateAppKey" data-args="${rcArgs(k.key_id,k.label)}">Rotate</button>`:"")
        +`<button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem" data-on-click="revokeAppKey" data-args="${rcArgs(k.key_id,k.label)}">Revoke</button>`;
      return `<div class="gr-row" style="cursor:default;flex-wrap:wrap">
      <span class="gr-name">${esc(k.label)} ${tags}</span>
      ${terms?`<span class="adm-row-s" style="flex-basis:100%">${terms}</span>`:""}
      <span class="adm-row-s">${used} · ends ${esc(String(k.expires_at).slice(0,10))}${ips}</span>
      ${btns}</div>`;
    }).join("")
    :'<div class="sched-empty">No app keys yet.</div>';
  const hookRows=webhooks.length?webhooks.map(w=>`<div class="gr-row" style="cursor:default;flex-wrap:wrap">
      <span class="gr-name" style="word-break:break-all">${esc(w.url)}</span>
      <span class="adm-row-s">${esc(w.events.join(", "))} · ${w.active?(w.last_status?esc(w.last_status==="ok"?"✅ delivering":"⚠️ "+w.last_status):"no deliveries yet"):"⏸ off"+(w.failures?" (kept failing)":"")}</span>
      <button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem" data-on-click="testWebhook" data-args="${rcArgs(w.id)}">Test</button>
      <button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem" data-on-click="toggleWebhook" data-args="${rcArgs(w.id,!w.active)}">${w.active?"Turn off":"Turn on"}</button>
      <button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem" data-on-click="deleteWebhook" data-args="${rcArgs(w.id)}">Delete</button></div>`).join("")
    :'<div class="sched-empty">No webhooks yet.</div>';
  const scopeBoxes=scopes.map(sc=>`<label style="margin-right:10px;font-size:.82rem"><input type="checkbox" class="ik-scope" value="${esc(sc)}" ${sc==="read"?"checked":""} ${sc==="admin"&&!you_are_owner?"disabled":""}/> ${esc(sc)}</label>`).join("");
  const eventBoxes=events.map(ev=>`<label style="margin-right:10px;font-size:.82rem"><input type="checkbox" class="iw-event" value="${esc(ev)}" checked/> ${esc(ev)}</label>`).join("");
  body.innerHTML=reveal+`
    <div class="adm-row-s" style="margin:4px 0 10px">Let another app read this group, take votes, or hear about changes. Send the developer the <a href="/help/api" target="_blank" rel="noopener">API guide</a>.</div>
    <div id="usage-body" class="usage-card"><div class="sched-empty">Loading usage…</div></div>
    <div class="adm-row-t" style="margin-top:6px">🔑 App keys</div>${keyRows}
    <div style="margin:8px 0 14px">
      <input id="ik-label" type="text" maxlength="60" placeholder="Which app? e.g. Club website" style="width:100%;margin-bottom:6px"/>
      <div style="margin-bottom:6px">${scopeBoxes}${you_are_owner?"":'<span class="adm-row-s"> (admin scope: owners only)</span>'}</div>
      <details style="margin-bottom:8px"><summary class="adm-row-s" style="cursor:pointer">Agreement &amp; limits (for a partner organisation)</summary>
        <input id="ik-partner" type="text" maxlength="100" placeholder="Organisation, e.g. Playfield Ltd" style="width:100%;margin:6px 0"/>
        <input id="ik-contact" type="text" maxlength="254" placeholder="Their contact (email or phone)" style="width:100%;margin-bottom:6px"/>
        <input id="ik-agreement" type="text" maxlength="100" placeholder="Agreement reference, e.g. AGR-2026-014" style="width:100%;margin-bottom:6px"/>
        <input id="ik-ips" type="text" maxlength="600" placeholder="Only from these IPs (optional), e.g. 203.0.113.0/24" style="width:100%;margin-bottom:6px"/>
        <label class="adm-row-s" for="ik-days">Expires after</label>
        <select id="ik-days" style="margin-left:6px"><option value="30">30 days</option><option value="90">90 days</option><option value="180">6 months</option><option value="365" selected>1 year</option><option value="730">2 years</option></select>
        <div class="adm-row-s" style="margin-top:6px">You and the owners are reminded 14 and 3 days before it expires. Rotate gives the partner a new key while the old one keeps working for 7 days.</div>
      </details>
      <button class="btn btn-primary" style="padding:8px 14px;font-size:.85rem" data-on-click="createAppKey">＋ Make key</button>
    </div>
    <div class="adm-row-t">🪝 Webhooks</div>${hookRows}
    ${you_are_owner?"":'<div class="adm-row-s">Only a group owner can add webhooks — they send every vote and dues entry to another app.</div>'}
    <div style="margin:8px 0" class="${you_are_owner?"":"hidden"}">
      <input id="iw-url" type="url" maxlength="500" placeholder="https://your-app.example.com/rollcall-hook" style="width:100%;margin-bottom:6px"/>
      <div style="margin-bottom:6px">${eventBoxes}</div>
      <button class="btn btn-primary" style="padding:8px 14px;font-size:.85rem" data-on-click="createWebhook">＋ Add webhook</button>
    </div>`;
  loadUsage();   // the usage card was just re-rendered as "Loading…"
}
window.selectAll=function(el){try{el.select();}catch(_){}};
window.createAppKey=async function(){
  const label=($("ik-label").value||"").trim();
  const scopes=[...document.querySelectorAll(".ik-scope:checked")].map(x=>x.value);
  if(!label){$("ik-label").focus();return;}
  const val=id=>(($(id)&&$(id).value)||"").trim();
  const ips=val("ik-ips").split(/[\s,;]+/).filter(Boolean);
  const body={label,scopes,days:parseInt(val("ik-days")||"365",10)||365,
    ...(val("ik-partner")?{partner:val("ik-partner")}:{}),
    ...(val("ik-contact")?{contact:val("ik-contact")}:{}),
    ...(val("ik-agreement")?{agreement_ref:val("ik-agreement")}:{}),
    ...(ips.length?{allowed_ips:ips}:{})};
  try{
    const k=await _integCall("api-keys",{method:"POST",body:JSON.stringify(body)});
    _integ=await _integCall("integrations");
    renderIntegrations({title:`🔑 Key for ${k.label} (${k.scopes.join(", ")}) — expires ${k.expires_at}`,value:k.token});
  }catch(e){toast(e.message,4500);}
};
window.rotateAppKey=async function(id,label){
  if(!await _confirmAction(`Rotate the key for ${label}?\n\nYou get a new key with the same access. The old one keeps working for 7 more days, then stops — give the partner the new key before then.`))return;
  try{
    const k=await _integCall(`api-keys/${encodeURIComponent(id)}/rotate`,{method:"POST",body:"{}"});
    _integ=await _integCall("integrations");
    renderIntegrations({title:`🔑 New key for ${k.label} — the old one works until ${k.previous_expires_at}`,value:k.token});
  }catch(e){toast(e.message,4500);}
};
window.revokeAppKey=async function(id,label){
  if(!await _confirmAction(`Revoke the key for ${label}? That app stops working at once.`))return;
  try{await _integCall(`api-keys/${encodeURIComponent(id)}/revoke`,{method:"POST"});toast("Key revoked",2500);loadIntegrations();}
  catch(e){toast(e.message,4000);}
};
window.createWebhook=async function(){
  const url=($("iw-url").value||"").trim();
  const events=[...document.querySelectorAll(".iw-event:checked")].map(x=>x.value);
  if(!url){$("iw-url").focus();return;}
  try{
    const w=await _integCall("webhooks",{method:"POST",body:JSON.stringify({url,events})});
    _integ=await _integCall("integrations");
    renderIntegrations({title:"🪝 Signing secret — verifies X-RollCall-Signature",value:w.secret});
  }catch(e){toast(e.message,4500);}
};
window.testWebhook=async function(id){
  try{await _integCall(`webhooks/${id}/test`,{method:"POST"});toast("Test sent — refresh in a moment for the result",3500);setTimeout(loadIntegrations,4000);}
  catch(e){toast(e.message,4000);}
};
window.toggleWebhook=async function(id,active){
  try{await _integCall(`webhooks/${id}/active`,{method:"POST",body:JSON.stringify({active})});loadIntegrations();}
  catch(e){toast(e.message,4000);}
};
window.deleteWebhook=async function(id){
  if(!await _confirmAction("Delete this webhook? Undelivered events for it are dropped."))return;
  try{await _integCall(`webhooks/${id}/delete`,{method:"POST"});toast("Webhook deleted",2500);loadIntegrations();}
  catch(e){toast(e.message,4000);}
};

// ── Join requests ─────────────────────────────────────────────────────────
async function loadJoinRequests(){
  const body=document.getElementById("joins-body");
  const tog=document.getElementById("join-approval-toggle");
  if(tog&&groupData)tog.checked=!!groupData.join_approval;
  if(!body||!_idToken)return;
  body.innerHTML='<div class="sched-empty">Loading…</div>';
  try{
    const res=await fetch(`${API_GROUP}/join-requests`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Couldn't load requests");
    const reqs=(await res.json()).requests||[];
    const sub=document.getElementById("adm-mi-joins-sub");
    if(sub)sub.textContent=reqs.length?`${reqs.length} waiting`:"Who can join from the group link";
    body.innerHTML=reqs.length
      ?reqs.map(r=>`<div class="gr-row" style="cursor:default"><span class="gr-name">${esc(r.name||("User "+r.user_id))}</span>
          <button class="btn btn-primary" style="padding:6px 10px;font-size:.78rem" data-on-click="decideJoin" data-args="${rcArgs(r.user_id,true)}">Approve</button>
          <button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem" data-on-click="decideJoin" data-args="${rcArgs(r.user_id,false)}">Deny</button></div>`).join("")
      :`<div class="sched-empty">${groupData&&groupData.join_approval?"Nobody is waiting.":"Approval is off — anyone with the link can join."}</div>`;
    body.innerHTML+=await _removableMembersHtml();
  }catch(e){body.innerHTML=`<div class="sched-empty">${esc(e.message)}</div>`;}
}
// Members the page let in (people without Telegram; everyone in a web-only
// group) — Telegram members are removed in Telegram.
async function _removableMembersHtml(){
  try{
    const res=await fetch(`${API_GROUP}/members/removable`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)return "";
    const ms=((await res.json()).members||[]).filter(m=>m.user_id!==_verifiedUserId);
    const rows=ms.length?ms.map(m=>`<div class="gr-row" style="cursor:default"><span class="gr-name">${esc(m.name)}${m.role?` <span class="gr-tag">${esc(m.role)}</span>`:""}</span>
        <button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem" data-on-click="removeMember" data-args="${rcArgs(m.user_id,m.name)}">Remove</button></div>`).join("")
      :'<div class="sched-empty">Nobody to manage here yet — share the group link to invite people.</div>';
    return `<div class="adm-row-t" style="margin-top:14px">👥 Members without Telegram</div>
      <div class="adm-row-s" style="margin-bottom:6px">${groupData&&groupData.web_only?"Everyone in this group.":"Telegram members are managed in the Telegram group."} Removing keeps their past games and money records.</div>${rows}`;
  }catch(_){return "";}
}
window.removeMember=async function(userId,name){
  if(!await _confirmAction(`Remove ${name} from this group?\n\nThey stop getting its notifications and can't vote. Their past games and money records stay. They can ask to join again.`))return;
  try{
    const res=await fetch(`${API_GROUP}/members/remove`,{method:"POST",
      headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
      body:JSON.stringify({user_id:userId}),signal:AbortSignal.timeout(8000)});
    const d=await res.json().catch(()=>({}));
    if(!res.ok)throw new Error(d.detail||"Couldn't remove them");
    toast(`${name} was removed`,2500);
    loadJoinRequests();
  }catch(e){toast(e.message||"Couldn't remove them",4500);}
};
window.decideJoin=async function(userId,approve){
  try{
    const res=await fetch(`${API_GROUP}/join-requests/decide`,{method:"POST",
      headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
      body:JSON.stringify({user_id:userId,approve}),signal:AbortSignal.timeout(8000)});
    const d=await res.json().catch(()=>({}));
    if(!res.ok)throw new Error(d.detail||"Failed");
    toast(approve?`✅ ${d.name||"They"} joined`:"Request denied",2500);
    loadJoinRequests();
  }catch(e){toast(e.message||"Couldn't answer the request",4000);}
};
window.toggleJoinApproval=async function(enabled){
  const ok=await _patchGroupSetting({join_approval:enabled},()=>{
    const tog=document.getElementById("join-approval-toggle");
    if(tog)tog.checked=!enabled;
  });
  if(ok){
    if(groupData)groupData.join_approval=enabled;
    toast(enabled?"🚪 New members need approval":"🚪 Anyone with the link can join",2500);
    loadJoinRequests();
  }
};
let _adminSection=null;

function _showAdminLevel(section){
  const menu=document.getElementById("admin-menu");
  const quick=document.querySelector("#admin-card-body .adm-quick");
  Object.keys(ADMIN_SECTIONS).forEach(k=>{
    const p=document.getElementById(`adm-panel-${k}`);
    if(p)p.classList.toggle("hidden",k!==section);
  });
  // The menu level and the panel level are mutually exclusive: leaving both
  // on screen is what made the old card endless.
  const atRoot=!section;
  if(menu)menu.classList.toggle("hidden",!atRoot);
  if(quick)quick.classList.toggle("hidden",!atRoot);
  _adminSection=section||null;
}

window.openAdminSection=async function(name){
  const def=ADMIN_SECTIONS[name];
  if(!def)return;
  _showAdminLevel(name);
  const card=document.getElementById("admin-card");
  if(card)card.scrollIntoView({behavior:"smooth",block:"start"});
  if(def.load)await def.load();
};

window.closeAdminSection=function(){
  _showAdminLevel(null);
  const card=document.getElementById("admin-card");
  if(card)card.scrollIntoView({behavior:"smooth",block:"start"});
};

// Dues has its own card (it has a member-facing half), so the menu entry
// reveals and jumps to it rather than duplicating the controls here.
window.jumpToDuesAdmin=function(){
  const card=document.getElementById("dues-admin-card");
  if(!card||card.classList.contains("hidden")){showView("dues");return;}   // off, or loading: the tab says which
  const body=document.getElementById("dues-admin-body");
  const btn=document.getElementById("dues-admin-toggle");
  if(body&&body.classList.contains("hidden")){body.classList.remove("hidden");if(btn)btn.textContent="▲";}
  // The dues cards live in the Dues view now, so this is a change of
  // destination — scrolling to an element inside a hidden section would
  // simply do nothing.
  showView("dues");
  card.scrollIntoView({behavior:"smooth",block:"start"});
};

function _syncGroupSettingsCard(){
  if(!groupData)return;
  const ghostTog=document.getElementById("ghost-toggle");
  if(ghostTog)ghostTog.checked=groupData.ghost_tracking_enabled!==false;
  const limitInp=document.getElementById("ghost-limit-input");
  if(limitInp)limitInp.value=groupData.absent_limit||1;
  const adminTog=document.getElementById("admin-rights-toggle");
  if(adminTog)adminTog.checked=!!groupData.admin_rights;
}

function _syncTimezoneDisplay(){
  const el=document.getElementById("tz-current");
  if(!el||!groupData)return;
  el.textContent=groupData.timezone||"Asia/Kolkata";
}

window.doDetectTimezone=async function(){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);return;}
  let detected;
  try{
    detected=Intl.DateTimeFormat().resolvedOptions().timeZone;
  }catch(_){detected=null;}
  if(!detected){toast("Couldn't detect a timezone from this browser.",3000);return;}
  const current=groupData?.timezone||"Asia/Kolkata";
  if(detected===current){toast(`Already set to ${detected}.`,2500);return;}
  if(!await _confirmAction(`Detected ${detected} from this browser.\n\nSet this as the group's timezone? (Currently: ${current})`))return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/settings`,{
      method:"PATCH",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,timezone:detected}),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"Failed to set timezone");}
    if(groupData)groupData.timezone=detected;
    _syncTimezoneDisplay();
    toast(`🕐 Timezone set to ${detected}`,2500);
  }catch(e){toast(e.message||"Could not set timezone",4000);}
};

let _lastWebloginUrl="";
const WEBLOGIN_OTHER="__other__";

async function _loadWeblogInMembers(){
  const sel=document.getElementById("weblogin-member-select");
  if(!sel||!_idToken)return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/members`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)throw new Error();
    const data=await res.json();
    const members=data.members||[];
    const opts=members.map(m=>{
      const label=m.username?`${esc(m.first_name||"")} (@${esc(m.username)})`:esc(m.first_name||"?");
      return `<option value="${esc(m.user_id)}">${label}</option>`;
    }).join("");
    if(members.length){
      sel.innerHTML=opts+`<option value="${WEBLOGIN_OTHER}">✏️ Someone else (guest / proxy)</option>`;
    }else{
      // No real members yet — skip straight to the guest/proxy input
      // instead of offering a placeholder the admin has to click past.
      sel.innerHTML=`<option value="${WEBLOGIN_OTHER}" selected>✏️ Someone else (guest / proxy) — no members yet</option>`;
      onWebloginSelectChange();
    }
  }catch(_){
    sel.innerHTML=`<option value="${WEBLOGIN_OTHER}" selected>✏️ Someone else (guest / proxy)</option>`;
    onWebloginSelectChange();
  }
}

window.onWebloginSelectChange=function(){
  const sel=document.getElementById("weblogin-member-select");
  const row=document.getElementById("weblogin-name-row");
  const isOther=sel&&sel.value===WEBLOGIN_OTHER;
  row?.classList.toggle("hidden",!isOther);
  if(isOther)document.getElementById("weblogin-name-input")?.focus();
};

window.doIssueWeblogin=async function(){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);return;}
  const sel=document.getElementById("weblogin-member-select");
  const resultEl=document.getElementById("weblogin-result");
  const nameOut=document.getElementById("weblogin-result-name");
  const urlOut=document.getElementById("weblogin-result-url");

  if(sel&&sel.value&&sel.value!==WEBLOGIN_OTHER){
    // Real member — existing single-use Telegram-identity link.
    try{
      const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/issue-weblogin`,{
        method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({id_token:_idToken,user_id:Number(sel.value)}),
        signal:AbortSignal.timeout(10000),
      });
      if(!res.ok){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"Failed");}
      const data=await res.json();
      _lastWebloginUrl=data.login_url;
      if(nameOut)nameOut.textContent=`Link for ${data.member_name} — valid 7 days, single use`;
      if(urlOut)urlOut.textContent=data.login_url;
      resultEl?.classList.remove("hidden");
    }catch(e){toast(e.message||"Could not generate link.",4000);}
    return;
  }

  // Guest / proxy — plain pre-filled voting link, no backend call needed:
  // guest voting was already open to anyone typing any name, this is just
  // a convenience deep link, not an identity grant.
  const nameEl=document.getElementById("weblogin-name-input");
  const name=(nameEl?.value||"").trim();
  if(!name){toast("Enter a name.",2500);return;}
  const url=`${window.location.origin}/web/group/${URL_TOKEN}?guest=${encodeURIComponent(name.slice(0,64))}`;
  _lastWebloginUrl=url;
  if(nameOut)nameOut.textContent=`Guest link for ${name} — reusable, no expiry, pre-fills their name`;
  if(urlOut)urlOut.textContent=url;
  resultEl?.classList.remove("hidden");
  if(nameEl)nameEl.value="";
};

window.copyWebloginUrl=function(){
  if(!_lastWebloginUrl)return;
  if(navigator.clipboard){
    navigator.clipboard.writeText(_lastWebloginUrl)
      .then(()=>toast("Link copied!",2000))
      .catch(()=>toast(_lastWebloginUrl,5000));
  }else{
    toast(_lastWebloginUrl,5000);
  }
};

async function _saveVoteNotices(mode,hours){
  const fields={vote_notices:mode};
  if(mode==="bundled")fields.vote_digest_hours=hours;
  const before={shh_mode:groupData&&groupData.shh_mode,vote_digest_hours:groupData&&groupData.vote_digest_hours};
  const ok=await _patchGroupSetting(fields,()=>{});
  if(ok&&groupData){
    groupData.shh_mode=mode!=="each";
    groupData.vote_digest_hours=mode==="bundled"?hours:0;
    toast(mode==="bundled"?`📦 Bundled every ${hours}h`:mode==="silent"?"🔇 Silent":"🔔 Every vote",2000);
  }else if(groupData){Object.assign(groupData,before);}
  _syncShhToggle();
}

window.onVoteNoticesChange=function(mode){
  const hrs=parseInt(document.getElementById("vote-digest-hours")?.value,10);
  _saveVoteNotices(mode,hrs>=1&&hrs<=48?hrs:6);
};

window.doSaveVoteDigestHours=function(){
  const hrs=parseInt(document.getElementById("vote-digest-hours")?.value,10);
  if(!(hrs>=1&&hrs<=48)){toast("Pick 1 to 48 hours.",3000);return;}
  _saveVoteNotices("bundled",hrs);
};

window.toggleWeatherAlerts=async function(enabled){
  const ok=await _patchGroupSetting({weather_alerts:enabled},()=>{
    const tog=document.getElementById("weather-toggle");
    if(tog)tog.checked=!enabled;
  });
  if(ok)toast(enabled?"🌦 Weather alerts ON":"🌦 Weather alerts OFF",2000);
};

window.toggleLateTags=async function(enabled){
  const ok=await _patchGroupSetting({late_tagging:enabled},()=>{
    const tog=document.getElementById("late-tags-toggle");
    if(tog)tog.checked=!enabled;
  });
  if(ok){if(groupData)groupData.late_tagging=enabled;toast(enabled?"⏰ Late tags ON":"⏰ Late tags OFF",2000);}
};

window.setActivity=async function(value){
  const prev=(groupData&&groupData.activity)||"event";
  const ok=await _patchGroupSetting({activity:value},()=>{
    const sel=document.getElementById("activity-select");
    if(sel)sel.value=prev;
  });
  if(ok){
    if(groupData){
      groupData.activity=value;
      groupData.teams_enabled=value!=="event";
      if(value!=="event")groupData.sport=["football","hockey","futsal","basketball","cricket"].includes(value)?value:null;
    }
    toast({event:"🎉 Event — no teams",game:"🔢 Game — teams are numbered lists",
      football:"⚽ Football — teams go on a pitch",hockey:"🏑 Hockey — teams go on a pitch",
      futsal:"🥅 Futsal — teams go on a court",basketball:"🏀 Basketball — five a side on a court",cricket:"🏏 Cricket — give each player a role"}[value]||"Saved",2400);
    loadGroup().catch(()=>{});
  }
};

async function _patchGroupSetting(fields,revert){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);revert();return;}
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/settings`,{
      method:"PATCH",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,...fields}),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"Failed");}
    if(groupData)Object.assign(groupData,fields);
    return true;
  }catch(e){
    toast(e.message||"Could not save setting",3500);
    revert();
    return false;
  }
}

window.toggleGhostTracking=async function(enabled){
  const ok=await _patchGroupSetting({ghost_tracking_enabled:enabled},()=>{
    const tog=document.getElementById("ghost-toggle");
    if(tog)tog.checked=!enabled;
  });
  if(ok)toast(enabled?"👻 Ghost tracking ON":"👻 Ghost tracking OFF",2000);
};

window.toggleAdminRights=async function(enabled){
  const ok=await _patchGroupSetting({admin_rights:enabled},()=>{
    const tog=document.getElementById("admin-rights-toggle");
    if(tog)tog.checked=!enabled;
  });
  if(ok)toast(enabled?"🔒 Admin-only mode ON":"🔒 Admin-only mode OFF",2000);
};

window.doSaveGhostLimit=async function(){
  const inp=document.getElementById("ghost-limit-input");
  const v=parseInt(inp?.value,10);
  if(!v||v<1){toast("Limit must be ≥ 1",3000);return;}
  const prev=groupData?.absent_limit||1;
  const ok=await _patchGroupSetting({absent_limit:v},()=>{if(inp)inp.value=prev;});
  if(ok)toast("Ghost limit saved.",2000);
};

// ── New Rollcall modal ───────────────────────────────────────────────────
// Unifies the three previously-separate creation paths (title-only Start
// modal, title-only Schedule modal, and the full-field Templates section)
// into one form. No new storage: "Now" applies location/fee/limit/event
// day+time directly onto the rollcalls table columns start_rollcall already
// accepted (see services/rollcalls.py); "Schedule" always saves a template
// first (existing templates table) and either references it once from a
// scheduled_rollcalls row (its title column repurposed to hold the
// template's name) or sets its existing recurring schedule columns —
// exactly what the Templates section below already does.
let _nrcState={timing:"now",recurrence:"once"};

window.openNewRollcallModal=async function(){
  const m=document.getElementById("nrc-modal");
  if(m){m.style.display="flex";m.classList.remove("hidden");}
  _nrcState={timing:"now",recurrence:"once"};
  renderNewRollcallModalBody();
  if(!_templatesCache)await loadTemplatesSchedule().catch(()=>{});
  _nrcRenderTemplateOptions();
  const t=document.getElementById("nrc-title");
  if(t)setTimeout(()=>t.focus(),50);
};
window.closeNewRollcallModal=function(){
  const m=document.getElementById("nrc-modal");
  if(m){m.style.display="none";}
};

function renderNewRollcallModalBody(){
  const body=document.getElementById("nrc-body");
  if(!body)return;
  body.innerHTML=`
    <div id="nrc-template-row" style="margin-bottom:14px">
      <label style="font-size:.8rem;font-weight:600;color:var(--sub);display:block;margin-bottom:6px">Start from a template (optional)</label>
      <select id="nrc-template-select" data-on-change="_nrcOnTemplateSelect" data-args="${rcArgs(RC_VALUE)}" style="width:100%;box-sizing:border-box;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem">
        <option value="">— Start blank —</option>
      </select>
    </div>
    <label style="font-size:.8rem;font-weight:600;color:var(--sub);display:block;margin-bottom:6px">Title</label>
    <input id="nrc-title" type="text" placeholder="e.g. Sunday Cricket" maxlength="200" style="width:100%;box-sizing:border-box;padding:10px 12px;border:1.5px solid var(--border);border-radius:10px;font-size:.95rem;background:var(--card);color:var(--text);margin-bottom:12px"/>
    <div style="display:flex;gap:8px;margin-bottom:12px">
      <input id="nrc-location" type="text" placeholder="Location" maxlength="200" style="flex:1;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
      <input id="nrc-fee" type="text" placeholder="Fee" maxlength="50" style="flex:1;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
    </div>
    <input id="nrc-limit" type="number" min="1" max="1000" placeholder="Capacity (max attendees)" style="width:100%;box-sizing:border-box;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem;margin-bottom:16px"/>
    <label style="font-size:.8rem;font-weight:600;color:var(--sub);display:block;margin-bottom:6px">When should it start?</label>
    <div class="nrc-seg" style="margin-bottom:12px">
      <button type="button" class="nrc-seg-btn active" id="nrc-seg-now" data-on-click="_nrcSetTiming" data-args="${rcArgs("now")}">Now</button>
      <button type="button" class="nrc-seg-btn" id="nrc-seg-schedule" data-on-click="_nrcSetTiming" data-args="${rcArgs("schedule")}">Schedule</button>
    </div>
    <div id="nrc-timing-body"></div>
  `;
  _nrcRenderTimingBody();
}

// ── Close-time helpers ──────────────────────────────────────────────────
// "Closes at" is always optional in the UI — if left blank we default to
// end of day (23:59 local) rather than leaving the rollcall open forever
// by accident. This mirrors /set_rollcall_time's exact-datetime mechanic
// (services/settings.py::set_rollcall_time) applied at creation time
// instead of after the fact, and is deliberately NOT the weekday-based
// event_day/event_time picker — "next Xday" doesn't mean anything useful
// for a single one-off close time. The weekday picker is kept only for
// genuinely recurring templates (Weekly/Biweekly/Monthly below), where
// "closes next Xday" is the correct, repeatable concept.
function _nrcEndOfDayISO(baseDate){
  const d=new Date(baseDate);
  d.setHours(23,59,0,0);
  return d.toISOString();
}
function _nrcOffsetFromMs(openMs,closeMs){
  let diffMin=Math.round((closeMs-openMs)/60000);
  if(diffMin<0)diffMin=0;
  const days=Math.floor(diffMin/1440);diffMin-=days*1440;
  const hours=Math.floor(diffMin/60);const minutes=diffMin-hours*60;
  return{days,hours,minutes};
}

function _nrcRenderTimingBody(){
  const el=document.getElementById("nrc-timing-body");
  if(!el)return;
  const btn=document.getElementById("nrc-submit-btn");
  if(_nrcState.timing==="now"){
    if(btn)btn.textContent="Start →";
    el.innerHTML=`
      <label style="font-size:.78rem;font-weight:600;color:var(--sub);display:block;margin-bottom:6px">🏟 Closes at (optional) — this is also when the event happens</label>
      <input id="nrc-close-at" type="datetime-local" style="width:100%;box-sizing:border-box;padding:10px 12px;border:1.5px solid var(--border);border-radius:10px;font-size:.95rem;background:var(--card);color:var(--text);margin-bottom:4px"/>
      <div style="font-size:.72rem;color:var(--sub);margin-bottom:14px">Leave blank to auto-close at 11:59 PM today.</div>
      <label style="display:flex;align-items:center;gap:8px;margin-bottom:8px;cursor:pointer">
        <input type="checkbox" id="nrc-save-template-check" data-on-change="uiShowIfChecked" data-args="${rcArgs('nrc-save-template-row',RC_THIS)}"/>
        <span style="font-size:.85rem;font-weight:600">💾 Also save as a reusable template</span>
      </label>
      <div id="nrc-save-template-row" class="hidden" style="margin-bottom:4px">
        <input id="nrc-template-name" type="text" placeholder="Template name (for reuse — not shown to voters)" maxlength="50" value="${esc(_nrcState.templateName||"")}" data-on-input="_nrcSetTemplateName" data-args="${rcArgs(RC_VALUE)}" style="width:100%;box-sizing:border-box;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
      </div>
    `;
    return;
  }
  if(btn)btn.textContent="Schedule →";
  const eventDayOpts=WEEKDAYS.map(d=>`<option value="${d}" ${_nrcState.eventDay===d?"selected":""}>${d[0].toUpperCase()+d.slice(1)}</option>`).join("");
  el.innerHTML=`
    <div style="font-size:.75rem;color:var(--sub);margin-bottom:10px">Scheduling always saves these details as a template first, so it can repeat (or fire once) later.</div>
    <label style="font-size:.78rem;font-weight:600;color:var(--sub);display:block;margin-bottom:6px">Repeat</label>
    <select id="nrc-recurrence" data-on-change="_nrcOnRecurrenceChange" data-args="${rcArgs(RC_VALUE)}" style="width:100%;box-sizing:border-box;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem;margin-bottom:12px">
      <option value="once" ${_nrcState.recurrence==="once"?"selected":""}>Just once</option>
      <option value="daily" ${_nrcState.recurrence==="daily"?"selected":""}>Daily</option>
      <option value="weekly" ${_nrcState.recurrence==="weekly"?"selected":""}>Weekly</option>
      <option value="biweekly" ${_nrcState.recurrence==="biweekly"?"selected":""}>Every 2 weeks</option>
      <option value="monthly" ${_nrcState.recurrence==="monthly"?"selected":""}>Monthly</option>
    </select>
    <div id="nrc-rec-once" style="margin-bottom:12px">
      <label style="font-size:.78rem;font-weight:600;color:var(--sub);display:block;margin-bottom:6px">Opens for voting (your local time)</label>
      <input id="nrc-sched-at" type="datetime-local" style="width:100%;box-sizing:border-box;padding:10px 12px;border:1.5px solid var(--border);border-radius:10px;font-size:.95rem;background:var(--card);color:var(--text);margin-bottom:12px"/>
      <label style="font-size:.78rem;font-weight:600;color:var(--sub);display:block;margin-bottom:6px">🏟 Closes at (optional) — this is also when the event happens</label>
      <input id="nrc-close-at-once" type="datetime-local" style="width:100%;box-sizing:border-box;padding:10px 12px;border:1.5px solid var(--border);border-radius:10px;font-size:.95rem;background:var(--card);color:var(--text);margin-bottom:4px"/>
      <div style="font-size:.72rem;color:var(--sub)">Leave blank to auto-close at 11:59 PM that day.</div>
    </div>
    <div id="nrc-rec-daily" style="display:none;margin-bottom:12px">
      <input id="nrc-rec-dailytime" type="time" style="width:100%;box-sizing:border-box;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
    </div>
    <div id="nrc-rec-weekly" style="display:none;gap:8px;margin-bottom:12px">
      <select id="nrc-rec-day" style="flex:1;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem">${WEEKDAYS.map(d=>`<option value="${d}">${d[0].toUpperCase()+d.slice(1)}</option>`).join("")}</select>
      <input id="nrc-rec-time" type="time" style="flex:1;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
    </div>
    <div id="nrc-rec-monthly" style="display:none;gap:8px;margin-bottom:12px">
      <input id="nrc-rec-monthday" type="number" min="1" max="31" placeholder="Day (1-31)" style="flex:1;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
      <input id="nrc-rec-monthtime" type="time" style="flex:1;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
    </div>
    <div id="nrc-rec-eventclose" style="display:none;margin-bottom:12px">
      <label style="font-size:.78rem;font-weight:600;color:var(--sub);display:block;margin-bottom:6px">🏟 Event day &amp; time (when the game happens — closes voting, repeats every cycle)</label>
      <div style="display:flex;gap:8px">
        <select id="nrc-eventday" style="flex:1;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"><option value="">No fixed day</option>${eventDayOpts}</select>
        <input id="nrc-eventtime" type="time" value="${esc(_nrcState.eventTime||"")}" style="flex:1;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
      </div>
    </div>
    <div id="nrc-rec-expiry" style="display:none;margin-bottom:12px">
      <label style="font-size:.78rem;font-weight:600;color:var(--sub);display:block;margin-bottom:6px">Auto-disable this schedule after</label>
      <select id="nrc-expiry-mode" data-on-change="uiShowIfValue" data-args="${rcArgs('nrc-expiry-date-row',RC_THIS,'custom')}" style="width:100%;box-sizing:border-box;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem;margin-bottom:8px">
        <option value="12m">12 months</option>
        <option value="6m">6 months</option>
        <option value="custom">Custom date…</option>
      </select>
      <div id="nrc-expiry-date-row" class="hidden">
        <input id="nrc-expiry-date" type="date" style="width:100%;box-sizing:border-box;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
      </div>
      <div style="font-size:.72rem;color:var(--sub);margin-top:4px">The template stays — only the recurring schedule turns off, and you can re-enable it anytime.</div>
    </div>
    <div id="nrc-tmplname-required">
      <label style="font-size:.8rem;font-weight:600;color:var(--sub);display:block;margin-bottom:6px">Template name</label>
      <input id="nrc-template-name" type="text" placeholder="e.g. sunday-cricket" maxlength="50" value="${esc(_nrcState.templateName||"")}" data-on-input="_nrcSetTemplateName" data-args="${rcArgs(RC_VALUE)}" style="width:100%;box-sizing:border-box;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
    </div>
    <div id="nrc-tmplname-optional" style="display:none">
      <label style="display:flex;align-items:center;gap:8px;margin-bottom:8px;cursor:pointer">
        <input type="checkbox" id="nrc-once-save-template-check" ${_nrcState.templateName?"checked":""} data-on-change="uiShowIfChecked" data-args="${rcArgs('nrc-once-template-row',RC_THIS)}"/>
        <span style="font-size:.85rem;font-weight:600">💾 Also save as a reusable template</span>
      </label>
      <div id="nrc-once-template-row" class="${_nrcState.templateName?"":"hidden"}">
        <input id="nrc-once-template-name" type="text" placeholder="Template name (for reuse — not shown to voters)" maxlength="50" value="${esc(_nrcState.templateName||"")}" data-on-input="_nrcSetTemplateName" data-args="${rcArgs(RC_VALUE)}" style="width:100%;box-sizing:border-box;padding:9px 12px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.88rem"/>
      </div>
      <div style="font-size:.72rem;color:var(--sub);margin-top:4px">Leave unchecked and nothing is kept once this fires — no entry in your templates list.</div>
    </div>
  `;
  // Pre-fill the date picker default (1 hour from now) and the recurrence
  // day/time defaults the same way the old modals did.
  const atInp=document.getElementById("nrc-sched-at");
  if(atInp){
    const d=new Date(Date.now()+60*60*1000);
    const pad=n=>String(n).padStart(2,"0");
    atInp.value=`${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  const dailyTime=document.getElementById("nrc-rec-dailytime");
  if(dailyTime)dailyTime.value="09:00";
  const recTime=document.getElementById("nrc-rec-time");
  if(recTime)recTime.value="09:00";
  const monthTime=document.getElementById("nrc-rec-monthtime");
  if(monthTime)monthTime.value="09:00";
  _nrcOnRecurrenceChange(_nrcState.recurrence||"once");
}

// Resolves the expiry picker's selection ("6m"/"12m"/"custom") into a
// "YYYY-MM-DD" string, or null if the picker isn't in the DOM (Once mode,
// where a recurring schedule's expiry doesn't apply).
function _nrcResolveExpiryDate(){
  const mode=document.getElementById("nrc-expiry-mode")?.value;
  if(!mode)return null;
  if(mode==="custom"){
    const v=document.getElementById("nrc-expiry-date")?.value;
    return v||null;
  }
  const months=mode==="6m"?6:12;
  const d=new Date();
  d.setMonth(d.getMonth()+months);
  const pad=n=>String(n).padStart(2,"0");
  return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}`;
}

window._nrcSetTemplateName=function(v){
  _nrcState.templateName=v;
};

window._nrcSetTiming=function(mode){
  _nrcState.timing=mode;
  document.getElementById("nrc-seg-now")?.classList.toggle("active",mode==="now");
  document.getElementById("nrc-seg-schedule")?.classList.toggle("active",mode==="schedule");
  _nrcRenderTimingBody();
};

window._nrcOnRecurrenceChange=function(value){
  _nrcState.recurrence=value;
  const show=(id,on,display)=>{const e=document.getElementById(id);if(e)e.style.display=on?display:"none";};
  show("nrc-rec-once",value==="once","block");
  show("nrc-rec-daily",value==="daily","block");
  show("nrc-rec-weekly",value==="weekly"||value==="biweekly","flex");
  show("nrc-rec-monthly",value==="monthly","flex");
  show("nrc-rec-eventclose",value!=="once","block");
  show("nrc-rec-expiry",value!=="once","block");
  // Only "once" gets the optional template — every recurring type genuinely
  // needs a real, named template to hold its recurrence columns, so those
  // keep the always-required field unchanged.
  show("nrc-tmplname-required",value!=="once","block");
  show("nrc-tmplname-optional",value==="once","block");
};

function _nrcRenderTemplateOptions(){
  const sel=document.getElementById("nrc-template-select");
  if(!sel)return;
  const opts=(_templatesCache||[]).map(t=>`<option value="${esc(t.name)}">${esc(t.title||t.name)}</option>`).join("");
  sel.innerHTML=`<option value="">— Start blank —</option>${opts}`;
}

window._nrcOnTemplateSelect=function(name){
  const t=(_templatesCache||[]).find(x=>x.name===name);
  const set=(id,val)=>{const e=document.getElementById(id);if(e)e.value=val||"";};
  if(!t){
    set("nrc-title","");set("nrc-location","");set("nrc-fee","");set("nrc-limit","");
    set("nrc-eventday","");set("nrc-eventtime","");
    _nrcState.templateName="";_nrcState.eventDay="";_nrcState.eventTime="";
    const nameInp=document.getElementById("nrc-template-name");
    if(nameInp)nameInp.value="";
    const onceNameInp=document.getElementById("nrc-once-template-name");
    if(onceNameInp)onceNameInp.value="";
    const onceCheck=document.getElementById("nrc-once-save-template-check");
    if(onceCheck)onceCheck.checked=false;
    document.getElementById("nrc-once-template-row")?.classList.add("hidden");
    return;
  }
  set("nrc-title",t.title||t.name);
  set("nrc-location",t.location);
  set("nrc-fee",t.fee);
  set("nrc-limit",t.limit||"");
  set("nrc-eventday",t.event_day||"");
  set("nrc-eventtime",t.event_time||"");
  // eventday/eventtime inputs only exist in the DOM in Schedule ->
  // Weekly/Biweekly/Monthly mode — stash the value in state too (same
  // pattern as templateName) so it's restored correctly if the user picks
  // a template while on the Now/Once tab and switches to Weekly later.
  _nrcState.eventDay=t.event_day||"";
  _nrcState.eventTime=t.event_time||"";
  _nrcState.templateName=name;
  const nameInp=document.getElementById("nrc-template-name");
  if(nameInp)nameInp.value=name;
  // "Once" mode's optional name field mirrors the same pick — starting from
  // an existing template implies wanting to keep updating THAT one, so the
  // checkbox is pre-checked rather than left for the admin to notice and tick.
  const onceNameInp=document.getElementById("nrc-once-template-name");
  if(onceNameInp)onceNameInp.value=name;
  const onceCheck=document.getElementById("nrc-once-save-template-check");
  if(onceCheck)onceCheck.checked=true;
  document.getElementById("nrc-once-template-row")?.classList.remove("hidden");
};

window.submitNewRollcall=async function(){
  if(!_idToken){toast("Verify your Telegram identity first.",3500);return;}
  const title=(document.getElementById("nrc-title")?.value||"").trim();
  if(!title){toast("Enter a title for the rollcall.",2500);return;}
  const location=(document.getElementById("nrc-location")?.value||"").trim()||null;
  const fee=(document.getElementById("nrc-fee")?.value||"").trim()||null;
  const limitVal=document.getElementById("nrc-limit")?.value;
  const limit=limitVal?parseInt(limitVal,10):null;

  const btn=document.getElementById("nrc-submit-btn");
  if(_nrcState.timing==="now"){
    const saveAsTemplate=document.getElementById("nrc-save-template-check")?.checked;
    const templateName=(document.getElementById("nrc-template-name")?.value||"").trim();
    if(saveAsTemplate&&!templateName){toast("Enter a name for the template.",2500);return;}
    // Closes-at is optional — a one-off exact date/time (see _nrcRenderTimingBody's
    // comment), defaulting to end of today if left blank so it never stays
    // open forever by accident.
    const closeAtLocal=document.getElementById("nrc-close-at")?.value;
    let finalizeAt;
    if(closeAtLocal){
      const ms=new Date(closeAtLocal).getTime();
      if(isNaN(ms)){toast("Invalid close date/time.",2500);return;}
      finalizeAt=new Date(ms).toISOString();
    }else{
      finalizeAt=_nrcEndOfDayISO(new Date());
    }
    if(btn){btn.disabled=true;btn.textContent="Starting…";}
    try{
      const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/start-rollcall`,{
        method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({
          id_token:_idToken,title,location,fee,limit,
          finalize_at:finalizeAt,
          save_as_template:saveAsTemplate?templateName:null,
        }),
        signal:AbortSignal.timeout(10000),
      });
      if(!res.ok){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"Failed to start rollcall");}
      closeNewRollcallModal();
      toast("✅ Rollcall started!",2500);
      activeTabIdx=0;
      await loadGroup();
      if(saveAsTemplate){_templatesCache=null;await loadTemplatesSchedule().catch(()=>{});}
    }catch(e){
      toast(e.message||"Could not start rollcall",4000);
    }finally{
      if(btn){btn.disabled=false;btn.textContent="Start →";}
    }
    return;
  }

  // Schedule path. RECURRING types always save/update a real template
  // first, then set its recurring schedule (existing templates columns) —
  // a repeat needs somewhere to keep living between firings, so a name is
  // genuinely required there. "Once" is different: schedule-once (below)
  // creates whatever template it needs internally and only keeps it if
  // asked to, so no name is required up front.
  const recurrence=_nrcState.recurrence;
  const onceSaveAsTemplate=document.getElementById("nrc-once-save-template-check")?.checked;
  const onceTemplateName=(document.getElementById("nrc-once-template-name")?.value||"").trim();
  if(recurrence==="once"&&onceSaveAsTemplate&&!onceTemplateName){
    toast("Enter a name for the template, or uncheck 'save as template'.",3000);return;
  }
  const templateName=recurrence==="once"
    ? (onceSaveAsTemplate?onceTemplateName:null)
    : (document.getElementById("nrc-template-name")?.value||"").trim();
  if(recurrence!=="once"&&!templateName){toast("Enter a template name — scheduling needs one to reuse.",3000);return;}

  let scheduledAt=null,schedDay=null,schedTime=null,monthDay=null;
  let offsetDays=null,offsetHours=null,offsetMinutes=null;
  let eventDay=null,eventTime=null;
  if(recurrence==="once"){
    const atLocal=document.getElementById("nrc-sched-at")?.value;
    if(!atLocal){toast("Pick a date and time.",2500);return;}
    const openMs=new Date(atLocal).getTime();
    if(isNaN(openMs)||openMs<=Date.now()){toast("Choose a future date and time.",3000);return;}
    scheduledAt=new Date(openMs).toISOString();
    // Closes-at is an exact date/time too (like the Now tab) — not a
    // weekday, since "next Xday" doesn't mean anything for a single
    // occurrence. Converted to an offset-from-open here because the fire
    // logic (services/templates.py::start_template) only learns the real
    // open time when the template actually fires, days later — offset_days/
    // hours/minutes are existing template columns built exactly for this
    // ("closes N days/hours after it opens").
    const closeAtLocal=document.getElementById("nrc-close-at-once")?.value;
    const closeMs=closeAtLocal?new Date(closeAtLocal).getTime():new Date(_nrcEndOfDayISO(new Date(openMs))).getTime();
    if(closeAtLocal&&isNaN(closeMs)){toast("Invalid close date/time.",2500);return;}
    ({days:offsetDays,hours:offsetHours,minutes:offsetMinutes}=_nrcOffsetFromMs(openMs,closeMs));
  }else if(recurrence==="monthly"){
    monthDay=parseInt(document.getElementById("nrc-rec-monthday")?.value,10);
    schedTime=document.getElementById("nrc-rec-monthtime")?.value;
    if(!monthDay||monthDay<1||monthDay>31){toast("Enter a day of month (1-31).",2500);return;}
    if(!schedTime){toast("Pick a time.",2500);return;}
    eventDay=document.getElementById("nrc-eventday")?.value||null;
    eventTime=document.getElementById("nrc-eventtime")?.value||null;
  }else if(recurrence==="daily"){
    schedTime=document.getElementById("nrc-rec-dailytime")?.value;
    if(!schedTime){toast("Pick a time.",2500);return;}
    eventDay=document.getElementById("nrc-eventday")?.value||null;
    eventTime=document.getElementById("nrc-eventtime")?.value||null;
  }else{
    schedDay=document.getElementById("nrc-rec-day")?.value;
    schedTime=document.getElementById("nrc-rec-time")?.value;
    if(!schedTime){toast("Pick a time.",2500);return;}
    eventDay=document.getElementById("nrc-eventday")?.value||null;
    eventTime=document.getElementById("nrc-eventtime")?.value||null;
  }
  if((eventDay&&!eventTime)||(!eventDay&&eventTime)){
    toast("Set both event day and time, or leave both blank.",3000);
    return;
  }
  let expiresAt=null;
  if(recurrence!=="once"){
    expiresAt=_nrcResolveExpiryDate();
    if(!expiresAt){toast("Pick a valid end date for the schedule.",2500);return;}
  }

  if(btn){btn.disabled=true;btn.textContent="Scheduling…";}
  try{
    if(recurrence==="once"){
      // ONE call — no separate template PUT. schedule_once() on the server
      // creates whatever template it needs internally (hidden and deleted
      // on fire, or real and kept, depending on save_as_template) — the
      // exact same function the /schedule_once Telegram command calls, so
      // "does this leave a template behind" answers identically either way.
      const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/scheduled-rollcalls`,{
        method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({
          id_token:_idToken,title,scheduled_at:scheduledAt,
          location,fee,limit:limit||null,
          offset_days:offsetDays,offset_hours:offsetHours,offset_minutes:offsetMinutes,
          save_as_template:onceSaveAsTemplate?onceTemplateName:null,
        }),
        signal:AbortSignal.timeout(10000),
      });
      if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to schedule rollcall");
    }else{
      const tmplBody={id_token:_idToken,title,location,fee,limit:limit||0,event_day:eventDay,event_time:eventTime};
      const tmplRes=await fetch(`/api/v1/web/group/${URL_TOKEN}/templates/${encodeURIComponent(templateName)}`,{
        method:"PUT",headers:{"Content-Type":"application/json"},
        body:JSON.stringify(tmplBody),
        signal:AbortSignal.timeout(8000),
      });
      if(!tmplRes.ok)throw new Error((await tmplRes.json().catch(()=>({}))).detail||"Failed to save template");

      const schedBody={id_token:_idToken,recurrence_type:recurrence,schedule_time:schedTime,expires_at:expiresAt};
      if(recurrence==="monthly")schedBody.monthly_day=monthDay;
      else if(recurrence!=="daily")schedBody.schedule_day=schedDay;
      const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/templates/${encodeURIComponent(templateName)}/schedule`,{
        method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify(schedBody),
        signal:AbortSignal.timeout(8000),
      });
      if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to set schedule");
    }
    closeNewRollcallModal();
    toast(recurrence==="once"?"✅ Rollcall scheduled!":"✅ Recurring schedule set!",2500);
    _templatesCache=null;
    await Promise.all([loadTemplatesSchedule().catch(()=>{}),_loadScheduledOnceList().catch(()=>{})]);
  }catch(e){
    toast(e.message||"Could not schedule rollcall",4000);
  }finally{
    if(btn){btn.disabled=false;btn.textContent="Schedule →";}
  }
};

// "Did the game happen?" — the same rule as Telegram's /erc
// (services/rollcalls.end_question): ask when the set time is still ahead,
// or when there is no time at all; once the time has passed, just confirm.
function _endQuestionDue(rc){
  return !rc||!rc.finalize_epoch||rc.finalize_epoch*1000>Date.now();
}
function _endqClose(){document.getElementById("endq-modal")?.classList.add("hidden");}
window.endqKeep=function(){_endqClose();};
window.endqReason=function(reason){
  const el=document.getElementById("endq-reason");
  if(el)el.value=reason;
};
window.endqPlayed=async function(){_endqClose();await _endRcWebNow();};
window.endqCancelled=async function(){
  const reason=(document.getElementById("endq-reason")?.value||"").trim();
  _endqClose();
  await _cancelRcWebNow(reason);
};

window.doEndRcWeb=async function(){
  if(!_idToken){toast("Verify your Telegram identity first.",3500);return;}
  if(!activeRcData){toast("No active rollcall to end.",2500);return;}
  if(_endQuestionDue(activeRcData)){
    const t=document.getElementById("endq-text");
    const name=activeRcData.title?`"${activeRcData.title}"`:"This rollcall";
    if(t)t.textContent=activeRcData.finalize_epoch
      ?`${name} is set for ${activeRcData.finalize_date||"later"} — it hasn't started yet.`
      :`${name} has no game time set.`;
    const r=document.getElementById("endq-reason");if(r)r.value="";
    document.getElementById("endq-modal")?.classList.remove("hidden");
    return;
  }
  if(!await _confirmAction(`End rollcall "${activeRcData.title}"? This cannot be undone.`))return;
  await _endRcWebNow();
};

async function _endRcWebNow(){
  if(!activeRcData){toast("No active rollcall to end.",2500);return;}
  const btn=document.getElementById("end-rc-btn");
  if(btn){btn.disabled=true;btn.textContent="Ending…";}
  try{
    const rollcall_num=activeTabIdx+1;
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/end-rollcall`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,rollcall_num,rollcall_id:activeRcData.rollcall_id}),
      signal:AbortSignal.timeout(10000),
    });
    if(!res.ok){
      const d=await res.json().catch(()=>({}));
      throw new Error(d.detail||"Failed to end rollcall");
    }
    toast("✅ Rollcall ended!",2500);
    activeTabIdx=0;
    await loadGroup();
  }catch(e){
    toast(e.message||"Could not end rollcall",4000);
  }finally{
    if(btn){btn.disabled=false;btn.textContent="⏹ End Active Rollcall";}
  }
}

// Cancel — /xrc parity. Unlike End, this records no stats at all: for a
// session that didn't happen (rain, too few players), not one that just
// finished. The reason field is read but never required.
window.doCancelRcWeb=async function(){
  if(!_idToken){toast("Verify your Telegram identity first.",3500);return;}
  if(!activeRcData){toast("No active rollcall to cancel.",2500);return;}
  if(!await _confirmAction(`Cancel rollcall "${activeRcData.title}"? No attendance will be recorded.`))return;
  const reasonEl=document.getElementById("cancel-rc-reason");
  await _cancelRcWebNow((reasonEl?.value||"").trim());
};

async function _cancelRcWebNow(reason){
  if(!activeRcData){toast("No active rollcall to cancel.",2500);return;}
  const reasonEl=document.getElementById("cancel-rc-reason");
  const btn=document.getElementById("cancel-rc-btn");
  if(btn){btn.disabled=true;btn.textContent="Cancelling…";}
  try{
    const rollcall_num=activeTabIdx+1;
    const body={id_token:_idToken,rollcall_num,rollcall_id:activeRcData.rollcall_id};
    if(reason)body.reason=reason;
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/cancel-rollcall`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify(body),
      signal:AbortSignal.timeout(10000),
    });
    if(!res.ok){
      const d=await res.json().catch(()=>({}));
      throw new Error(d.detail||"Failed to cancel rollcall");
    }
    toast("❌ Rollcall cancelled",2500);
    if(reasonEl)reasonEl.value="";
    activeTabIdx=0;
    await loadGroup();
  }catch(e){
    toast(e.message||"Could not cancel rollcall",4000);
  }finally{
    if(btn){btn.disabled=false;btn.textContent="🗑 Cancel Rollcall";}
  }
}

// ── Add someone (admin votes for a non-Telegram member — /sif parity) ────
// On the rollcall card, not in the admin menu. Names added before are
// suggested (most recent first) so "Ravi" is reused rather than a typo
// starting a new person the merge panel then has to fold back in.
let _proxyVoting=false;
let _guestNames=null;          // [{name,count,last_seen}] once loaded
let _guestNamesFor=null;       // URL_TOKEN they were loaded for
async function _loadGuestNames(){
  if(_guestNames&&_guestNamesFor===URL_TOKEN)return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/guest-names`,
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)return;   // suggestions are a help, never a blocker
    _guestNames=(await res.json()).guests||[];
    _guestNamesFor=URL_TOKEN;
  }catch(e){}
}
function _namesOnThisRollcall(){
  const d=activeRcData||{};
  return new Set([...(d.in||[]),...(d.out||[]),...(d.maybe||[]),...(d.waiting||[])]
    .map(u=>(u.name||"").toLowerCase()));
}
window.renderGuestSuggestions=function(){
  const box=document.getElementById("add-guest-sugg");
  if(!box)return;
  const q=(document.getElementById("proxy-name-input")?.value||"").trim().toLowerCase();
  const here=_namesOnThisRollcall();
  const list=(_guestNames||[]).filter(g=>!here.has(g.name.toLowerCase())
    &&(!q||g.name.toLowerCase().includes(q))&&g.name.toLowerCase()!==q);
  // Names starting with what was typed first, then the rest; recency
  // order (the server's) within each.
  list.sort((a,b)=>(b.name.toLowerCase().startsWith(q))-(a.name.toLowerCase().startsWith(q)));
  box.innerHTML=list.slice(0,8).map(g=>
    `<button type="button" class="add-guest-chip" data-on-click="pickGuestName" data-args="${rcArgs(g.name)}">${esc(g.name)}${g.count?`<span class="agc-n">${g.count}×</span>`:""}</button>`).join("");
};
window.pickGuestName=function(name){
  const el=document.getElementById("proxy-name-input");
  if(!el)return;
  el.value=name;
  el.focus();
  renderGuestSuggestions();
};
window.openAddGuest=async function(){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);return;}
  document.getElementById("add-guest-open")?.classList.add("hidden");
  document.getElementById("add-guest-form")?.classList.remove("hidden");
  document.getElementById("proxy-name-input")?.focus();
  renderGuestSuggestions();
  await _loadGuestNames();
  renderGuestSuggestions();
};
window.closeAddGuest=function(){
  const el=document.getElementById("proxy-name-input");
  if(el)el.value="";
  document.getElementById("add-guest-form")?.classList.add("hidden");
  document.getElementById("add-guest-open")?.classList.remove("hidden");
};
window.addGuestKey=function(ev){
  // Not while an IME is composing — that Enter picks a word, not "add".
  if(ev&&ev.key==="Enter"&&!ev.isComposing&&ev.keyCode!==229){ev.preventDefault();doProxyVoteWeb("in");}
  else if(ev&&ev.key==="Escape")closeAddGuest();
};
window.doProxyVoteWeb=async function(voteType){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);return;}
  if(!activeRcData){toast("No active rollcall.",2500);return;}
  if(_proxyVoting)return;
  const nameEl=document.getElementById("proxy-name-input");
  const name=(nameEl?.value||"").trim();
  if(!name){toast("Type a name or pick one first.",2500);nameEl?.focus();return;}
  _proxyVoting=true;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/proxy-vote`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,rollcall_num:activeTabIdx+1,rollcall_id:activeRcData.rollcall_id,proxy_name:name,vote:voteType,surface:_surface()}),
      signal:AbortSignal.timeout(10000),
    });
    if(!res.ok){
      const d=await res.json().catch(()=>({}));
      throw new Error(d.detail||"Could not add them");
    }
    const updated=await res.json();
    // A new name joins the suggestions straight away, at the top.
    if(_guestNames&&!_guestNames.some(g=>g.name.toLowerCase()===name.toLowerCase()))
      _guestNames.unshift({name,count:1,last_seen:null});
    // Stay open for the next one — adding three guests is three names, not
    // three trips through a menu.
    if(nameEl){nameEl.value="";nameEl.focus();}
    toast(`➕ Added ${name} as ${voteType.toUpperCase()}`,2500);
    _rollcallChanged(updated);
    renderGuestSuggestions();
  }catch(e){
    toast(e.message||"Could not add them",4000);
  }finally{
    _proxyVoting=false;
  }
};

// ── Scheduled (one-time) list — promoted out of the old schedule modal
// into its own persistent collapsible admin-card section. Only the one-off
// entries created via New Rollcall's Schedule → Just once path; recurring
// schedules live in the Templates section above. Items whose title
// references a saved template (the unified flow's one-time path always
// does) get the template's real fields from the backend for a richer row.
let _scheduledOnceOpen=false,_scheduledOnceCache=null;

// Called when the Scheduled panel is opened from the admin menu. Always
// refetches: a one-off that already fired should disappear from the list the
// next time you look at it.
async function _ensureScheduledOnceLoaded(){
  _scheduledOnceOpen=true;
  await _loadScheduledOnceList();
}

async function _loadScheduledOnceList(){
  const body=document.getElementById("scheduled-once-body");
  if(!body||!_idToken)return;
  body.innerHTML='<div class="sched-empty">Loading…</div>';
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/scheduled-rollcalls`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(5000)});
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to load");
    const d=await res.json();
    _scheduledOnceCache=d.items||[];
    _renderScheduledOnceList();
  }catch(e){
    body.innerHTML=`<div class="sched-empty">${esc(e.message||"Could not load")}</div>`;
  }
}

function _renderScheduledOnceList(){
  const body=document.getElementById("scheduled-once-body");
  if(!body)return;
  const items=_scheduledOnceCache||[];
  if(!items.length){body.innerHTML='<div class="sched-empty">No one-time rollcalls scheduled.</div>';return;}
  body.innerHTML=items.map(item=>{
    const dt=new Date(item.scheduled_at);
    const label=isNaN(dt)?item.scheduled_at:dt.toLocaleString(undefined,{month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"});
    const displayTitle=item.display_title||item.title;
    const meta=[item.location,item.fee?_feeText(item.fee):null,item.limit?`Cap ${item.limit}`:null].filter(Boolean).join(" · ");
    return `<div class="sched-item">
      <div class="sched-item-info">
        <div class="sched-item-title">${esc(displayTitle)}</div>
        <div class="sched-item-time">📅 ${esc(label)}</div>
        ${meta?`<div class="upcoming-meta">${esc(meta)}</div>`:""}
      </div>
      <button class="sched-cancel-btn" data-on-click="cancelScheduledOnce" data-args="${rcArgs(item.id)}">Cancel</button>
    </div>`;
  }).join("");
}

window.cancelScheduledOnce=async function(id){
  if(!_idToken)return;
  if(!await _confirmAction("Cancel this scheduled rollcall?"))return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/scheduled-rollcalls/${id}`,{
      method:"DELETE",headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000),
    });
    if(!res.ok&&res.status!==204){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"Failed");}
    toast("Scheduled rollcall cancelled.",2000);
    await _loadScheduledOnceList();
  }catch(e){toast(e.message||"Could not cancel",3500);}
};

// ── Bookmark / share group URL ────────────────────────────────────────────
window.copyGroupLink=function(){
  const url=window.location.origin+`/web/group/${URL_TOKEN}`;
  if(navigator.clipboard){
    navigator.clipboard.writeText(url).then(()=>toast("📋 Link copied — share it!",2800)).catch(()=>toast(url,5000));
  }else{toast(url,5000);}
};
window.shareGroupLink=function(){
  const url=window.location.origin+`/web/group/${URL_TOKEN}`;
  if(navigator.share){navigator.share({title:"RollCall",url}).catch(()=>{});}
};

// ── Dues ───────────────────────────────────────────────────────────────────
const DUES_API=`/api/v1/web/group/${URL_TOKEN}/dues`;
const _FUND="Treasury Fund Balance";   // the same name as in Telegram (services/dues.FUND)
let _duesTiers=[],_fundTx=null;   // penalty tiers; fund history (loaded on tap)
let _duesSettings=null;    // cached settings (upi_vpa, mode)
let _dueGame=null;         // the game picked on my dues (rollcall id as text); null = everything
let _duesMemberData=null;  // my_dues response
let _duesSummaryData=null; // summary response (admin)


async function _duesGet(path,params={}){
  const q=new URLSearchParams(params);
  const r=await fetch(`${DUES_API}${path}?${q}`,{headers:{"X-Identity-Token":_idToken||""},signal:AbortSignal.timeout(10000)});
  if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.detail||"Request failed");}
  return r.json();
}

// Populates the QR <img> once a short-lived, single-purpose token is minted
// — fire-and-forget from the (synchronous) render path rather than making
// the whole render chain async just for this one image.
async function _loadQrImages(){
  if(!document.querySelector(".dues-qr-img"))return;
  try{
    const{token}=await _duesGet("/qr-token");
    // Re-check the element is still in the DOM — a fast re-render (e.g.
    // switching tabs) could have replaced it while this fetch was in flight.
    document.querySelectorAll(".dues-qr-img").forEach(img=>{
      img.src=`${DUES_API}/qr?id_token=${encodeURIComponent(token)}&amount=${img.dataset.amount}&payee=${img.dataset.i}${img.dataset.game?`&game=${img.dataset.game}`:""}&_t=${Date.now()}`;});
  }catch(e){
    console.warn("QR token fetch failed:",e.message);
  }
}

// The unit this page's amounts are in: the server refuses a page from before
// ₹ had paise, whose 300 would be read as ₹3.
const _duesHeaders=()=>({"Content-Type":"application/json","X-Money-Decimals":String(_cur.decimals)});
const _duesPost=(path,body={})=>_duesSend("POST",path,body);
async function _duesSend(method,path,body={}){
  const r=await fetch(`${DUES_API}${path}`,{
    method,headers:_duesHeaders(),
    body:JSON.stringify({...body,id_token:_idToken||""}),
    signal:AbortSignal.timeout(12000),
  });
  if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.detail||"Request failed");}
  return r.json();
}

async function _duesPatch(path,body={}){
  const r=await fetch(`${DUES_API}${path}`,{
    method:"PATCH",headers:_duesHeaders(),
    body:JSON.stringify({...body,id_token:_idToken||""}),
    signal:AbortSignal.timeout(10000),
  });
  if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.detail||"Request failed");}
}

// What the Dues tab says when there is no balance to show: signed out, off, or
// it couldn't load. Its own card: written into the member card, "sign in"
// replaced the balance rows, and signing in then had nowhere to draw them.
function _syncDuesJump(){
  // An admin who also has dues of their own: one tap past them.
  const shown=id=>!document.getElementById(id)?.classList.contains("hidden");
  document.getElementById("dues-jump")?.classList.toggle("hidden",!(shown("dues-member-card")&&shown("dues-admin-card")));
}
function _duesNote(html){
  const el=document.getElementById("dues-note-card");
  if(!el)return;
  el.innerHTML=html||"";
  el.classList.toggle("hidden",!html);
}
async function loadDuesSection(){try{await _loadDues();}finally{_syncDuesJump();}}
window.reloadDues=function(){loadDuesSection().catch(()=>{});};
window.turnOnDues=async function(){
  if(!await _confirmAction("Turn on dues for this group?\n\nGames that end from now on can be settled here: who owes what, who has paid, and the group fund. Earlier games are not charged. The group is told in Telegram."))return;
  try{
    await _duesPostEmpty("/enable");
    groupData.dues_enabled=true;
    toast("💰 Dues is on",3000);
    _syncViewTabs();showView("dues");
    await loadDuesSection();
  }catch(e){toast(e.message||"Couldn't turn on dues",4500);}
};
async function _duesPostEmpty(path){       // a 204 answer: no body to read
  const r=await fetch(`${DUES_API}${path}`,{method:"POST",headers:_duesHeaders(),
    body:JSON.stringify({id_token:_idToken||""}),signal:AbortSignal.timeout(12000)});
  if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.detail||"Request failed");}
}
async function _loadDues(){
  if(!IS_GROUP)return;
  const duesEnabled=groupData&&groupData.dues_enabled;
  const memberCard=document.getElementById("dues-member-card");
  const adminCard=document.getElementById("dues-admin-card");
  const duesItem=document.getElementById("adm-mi-dues");
  if(duesItem)duesItem.style.display=_isWebAdmin?"":"none";
  const duesSub=document.getElementById("adm-mi-dues-sub");
  if(duesSub)duesSub.textContent=duesEnabled?"Balances, settle a game, penalties":"Off. Turn on to track who owes";
  if(!duesEnabled||!_isWebAdmin)adminCard?.classList.add("hidden");
  if(!duesEnabled||!_idToken)memberCard?.classList.add("hidden");
  if(!duesEnabled){
    _duesNote(_isWebAdmin?`<div class="dues-note"><div class="dues-note-t">💰 Dues is off for this group</div>
      <p>Split each game's cost, see who owes and who has paid, and keep a group fund.</p>
      <button class="btn btn-primary" data-on-click="turnOnDues">Turn on dues</button></div>`:"");
    return;
  }
  if(!_idToken){
    _duesNote('<div class="dues-note"><div class="dues-note-t">💰 Dues</div><p>Sign in to see what you owe and your payments.</p><button class="btn btn-primary" data-on-click="openSignIn">Sign in</button></div>');
    return;
  }
  // Verified member: fetch /my (contains VPA + self_paid_mode already)
  try{
    _duesMemberData=await _duesGet("/my");
    // Also fetch fund balance which any member can see
    const fundData=await _duesGet("/fund").catch(()=>null);
    if(fundData)_duesMemberData._fund_balance=fundData.fund_balance;
    renderMemberDues();
    memberCard?.classList.remove("hidden");
    _duesNote("");
  }catch(e){
    console.warn("dues/my failed:",e.message);
    if(memberCard?.classList.contains("hidden"))
      _duesNote(`<div class="dues-note"><div class="dues-note-t">💰 Dues</div><p>Couldn't load your dues: ${esc(e.message||"no answer")}</p><button class="btn btn-secondary" data-on-click="reloadDues">Try again</button></div>`);
  }
  // Admin: fetch settings, summary, and close preview
  if(_isWebAdmin){
    try{
      let t;
      [_duesSettings,_duesSummaryData,t]=await Promise.all([
        _duesGet("/settings"),
        _duesGet("/summary"),
        _duesGet("/tiers").catch(()=>null),
      ]);
      if(t)_duesTiers=t.tiers||[];
      _fundTx=null;
      loadSettle();
      // Update fund row in member card now that summary is loaded
      _showFund();
      renderAdminDues();
      adminCard?.classList.remove("hidden");
    }catch(e){
      console.warn("dues/summary failed:",e.message);
      if(adminCard?.classList.contains("hidden"))
        _duesNote(`<div class="dues-note"><p>Couldn't load the group's dues: ${esc(e.message||"no answer")}</p><button class="btn btn-secondary" data-on-click="reloadDues">Try again</button></div>`);
    }
  }
}

function _showFund(){
  const el=document.getElementById("dues-fund-row");
  if(el)el.innerHTML=`🏦 Treasury Fund Balance: <span class="dues-fund-balance">${esc(_money(_duesSummaryData.fund_balance||0))}</span>`;
}
function renderMemberDues(){
  if(!_duesMemberData)return;
  const{balance,entries,upi_vpa,dues_self_paid_mode}=_duesMemberData;
  const vpa=upi_vpa||(_duesSettings&&_duesSettings.upi_vpa)||null;
  const mode=dues_self_paid_mode||"auto";
  // One game or everything: the amounts, whom to pay and "I've paid" follow.
  const games=_duesMemberData.games||[];
  const g=balance>0?games.find(x=>String(x.rollcall_id)===_dueGame):null;
  if(!g)_dueGame=null;
  const due=g?g.amount:balance;

  // Balance row — don't show 0 when settled, just the tick
  const balEl=document.getElementById("dues-balance-row");
  if(balEl){
    if(balance>0){
      balEl.innerHTML=`<div class="dues-balance-amount owed">${esc(_money(balance))}</div><div class="dues-balance-label">you owe</div>${_whyIOwe()}${_gameTabs(games)}${g?_oneGame(g):""}`;
      balEl.querySelectorAll(".dues-game-tab").forEach(b=>b.addEventListener("click",()=>{
        _dueGame=b.dataset.game||null;renderMemberDues();
        document.querySelector(`.dues-game-tab[data-game="${_dueGame||""}"]`)?.focus();}));
    }else if(balance<0){
      balEl.innerHTML=`<div class="dues-balance-amount credit">${esc(_money(Math.abs(balance)))}</div><div class="dues-balance-label">in credit</div><p class="dues-settings-sub">${_duesMemberData.why?`Why: ${esc(_duesMemberData.why)}. `:""}It comes off your next game by itself.</p>`;
    }else{
      balEl.innerHTML=`<div class="dues-balance-amount settled" style="font-size:2.5rem">✓</div><div class="dues-balance-label">All settled</div>`;
    }
  }

  // Pay row (only when balance > 0 and VPA is set)
  const payEl=document.getElementById("dues-pay-row");
  if(payEl){
    // One block per person to pay (services.dues.payees): the game's cost to
    // its collector, penalties to the fund. The amounts add up to the balance.
    const all=(g?g.payees:_duesMemberData.payees)||[];
    if(balance>0&&all.length){
      // UPI (and its QR) is India's rail: INR groups only. Others get the
      // group's payment details to copy. The QR is for paying from another
      // screen: open on a computer, one tap away on a phone.
      const wide=matchMedia("(pointer:fine)").matches;
      let html=all.map((p,i)=>{
        const who=p.to||p.receiver_name||"the group";
        if(!p.upi)return `<div class="dues-pay"><div class="dues-pay-t">${esc(_money(p.amount))} to ${esc(who)}</div>
          <div class="dues-pay-who">No ${_upiOk()?"UPI ID":"payment details"} saved. Ask ${p.receiver_name?esc(p.receiver_name):"an admin"} how to pay.</div></div>`;
        const upiLink=`upi://pay?pa=${encodeURIComponent(p.upi)}&am=${_moneyNum(p.amount)}&cu=INR&tn=RollCall`;
        return `<div class="dues-pay">`+(_upiOk()?`<a href="${esc(upiLink)}" class="dues-upi-btn">💳 Pay ${esc(_money(p.amount))} to ${esc(who)}</a>`
          :`<div class="dues-pay-t">${esc(_money(p.amount))} to ${esc(who)}</div>`)+
        `<div class="dues-vpa-row">
          <span class="dues-vpa-text">${esc(p.upi)}</span>
          <button class="dues-vpa-copy" data-i="${i}">📋 Copy</button>
        </div>`+
        // src is set below once a short-lived QR token is minted — an <img>
        // can't send the X-Identity-Token header, so the long-lived id_token
        // never goes in this URL (see dues_qr_token route).
        (_upiOk()?`<details class="dues-qr-wrap"${wide?" open":""}><summary>Show QR code</summary><img class="dues-qr-img" data-i="${i}" data-amount="${p.amount}"${g?` data-game="${g.rollcall_id}"`:""} alt="QR code to pay ${esc(_money(p.amount))} to ${esc(who)}" loading="lazy"/></details>`:"")+`</div>`;
      }).join("");
      if(mode==="auto"){
        html+=`<button class="dues-self-paid-btn" id="self-paid-btn" data-amount="${due}">✅ I've paid ${esc(_money(due))}${g?" for this game":""}</button>`;
      }
      payEl.innerHTML=html;
      payEl.classList.remove("hidden");
      if(_upiOk())_loadQrImages();
      // Attach self-paid listener safely (avoids onclick-in-attribute XSS surface)
      const spBtn=payEl.querySelector("#self-paid-btn");
      if(spBtn)spBtn.addEventListener("click",()=>doSelfPaid(due,g));
      payEl.querySelectorAll(".dues-vpa-copy").forEach(c=>c.addEventListener("click",()=>copyVpa(all[+c.dataset.i].upi)));
    }else{
      payEl.classList.add("hidden");
    }
  }

  // Ledger — closed until asked for, then left as it is on a redraw
  const ledEl=document.getElementById("dues-ledger-body");
  if(ledEl){
    if(!entries||!entries.length){
      ledEl.innerHTML=`<p class="dues-ledger-empty">No entries yet.</p>`;
    }else{
      const rows=entries.slice(0,20).map(e=>{
        const isCr=e.amount<0;
        const amtCls=isCr?"credit":"owed";
        const sign=isCr?"−":"";
        const typeLabel=e.entry_type==="penalty"&&e.amount<0?"Penalty removed":e.entry_type==="payment"&&e.amount>0?"Paid back":_entryTypeLabel(e.entry_type);
        const date=(e.created_at||"").slice(0,10);
        return `<tr><td>${esc(typeLabel)}<br/><span style="font-size:.72rem;color:var(--sub)">${e.game?`${esc(e.game)} · `:""}${esc(date)}</span></td><td class="${amtCls}">${sign}${esc(_money(Math.abs(e.amount)))}</td></tr>`;
      }).join("");
      ledEl.innerHTML=`<table class="dues-ledger-table">${rows}</table>`;
    }
  }

  // Fund — show from either admin summary or member's own /fund fetch
  const fundEl=document.getElementById("dues-fund-row");
  if(fundEl){
    const bal=(_duesSummaryData&&_duesSummaryData.fund_balance)
              ??(_duesMemberData&&_duesMemberData._fund_balance);
    if(bal!=null)fundEl.innerHTML=`🏦 Treasury Fund Balance: <span class="dues-fund-balance">${esc(_money(bal))}</span>`;
  }
}

// "Sunday Turf ₹171.43 · Penalties ₹50": what the balance is made of.
function _whyIOwe(){
  const games=_duesMemberData.games||[],sum=k=>games.reduce((t,x)=>t+x[k],0);
  const li=(a,n)=>`<li><span>${esc(a)}</span><b>${esc(_money(n))}</b></li>`;
  return games.length?`<ul class="dues-why">${li("Game fees",sum("share"))}${li("Penalties",sum("fines"))}</ul>`:"";
}
// Game by game: "All", then each game with its day; one game needs no choice.
function _gameTabs(games){
  if(!games.length)return "";
  if(games.length===1)return `<p class="dues-settings-sub">${esc(games[0].on)}</p>`;
  const tab=(id,label,n)=>`<button type="button" class="dues-game-tab" data-game="${id}" aria-pressed="${String((_dueGame||"")===String(id))}">${esc(label)}<b>${esc(_money(n))}</b></button>`;
  return `<div class="dues-game-tabs" role="group" aria-label="Your dues game by game">${tab("","All games",_duesMemberData.balance)}${games.map(x=>tab(x.rollcall_id,x.on,x.amount)).join("")}</div>`;
}
function _oneGame(g){
  const li=(a,n)=>n?`<li><span>${esc(a)}</span><b>${esc(_money(n))}</b></li>`:"";
  return `<div class="dues-one"><b>${esc(g.on)}</b><ul class="dues-why">${li("Game fee",g.share)}${li("Penalty",g.fines)}</ul></div>`;
}

function _entryTypeLabel(t){
  const map={share:"Game share",adhoc:"Late joiner",penalty:"Penalty",penalty_late:"Late penalty",
    penalty_ditch:"No-show penalty",payment:"Payment",waiver:"Waiver",
    reimbursement:"Reimbursement",received:"Collected from players",cancel_credit:"Reversal",adjustment:"Adjustment"};
  return map[t]||t;
}

function copyVpa(vpa){
  const text=typeof vpa==="string"?vpa:(vpa&&vpa.getAttribute&&vpa.getAttribute("data-vpa"))||"";
  if(!text)return;
  if(navigator.clipboard){navigator.clipboard.writeText(text).then(()=>toast("VPA copied!",2000)).catch(()=>toast(text,4000));}
  else toast(text,4000);
}

function doSelfPaid(amount,game=null){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);return;}
  _showDuesModal(
    "Record payment",
    `Confirm the amount you paid${game?` for ${game.on}`:""} (${_cur.symbol.trim()}):`,
    _moneyNum(amount),
    async(val)=>{
      const typed=_moneyIn(val);
      if(isNaN(typed))throw new Error(_cur.decimals?`Enter an amount like ${_cur.symbol}12.50.`:"Enter a whole amount.");
      const amt=Math.min(typed,amount); // cap at outstanding
      if(amt<=0)throw new Error("Enter a positive amount.");
      await _duesPost("/self-paid",{amount:amt,...(game?{game:game.rollcall_id}:{})});
      toast("✅ Recorded!",2500);
      _duesMemberData=await _duesGet("/my");
      const fundData=await _duesGet("/fund").catch(()=>null);
      if(fundData)_duesMemberData._fund_balance=fundData.fund_balance;
      renderMemberDues();
      if(_isWebAdmin){_duesSummaryData=await _duesGet("/summary");renderAdminDues();}
    }
  );
}

window.toggleDuesMember=function(){
  const body=document.getElementById("dues-member-body");
  const btn=document.getElementById("dues-member-toggle");
  if(!body||!btn)return;
  const hidden=body.classList.toggle("hidden");
  btn.textContent=hidden?"▼":"▲";
};

window.toggleDuesLedger=function(){
  const body=document.getElementById("dues-ledger-body");
  const ch=document.getElementById("dues-ledger-chevron");
  if(!body)return;
  const hidden=body.classList.toggle("hidden");
  if(ch)ch.textContent=hidden?"▼":"▲";
};

// ── Admin dues ────────────────────────────────────────────────────────────
// Three jobs and the settings, one at a time: what needs doing, settling a
// game, and the money (balances, fund, past games).
let _duesTab="todo";
let _oweBy="person",_oweOpen=null;   // who still owes: the view picked; games unfolded
const _oweGames=()=>(_duesSummaryData&&_duesSummaryData.games)||[];
window.oweBy=function(v){_oweBy=v;renderTodo();document.querySelector(`#dues-owe-by [data-v="${v}"]`)?.focus();};
// The same people as the list by person: amounts add up to the same total.
function _oweGamesHtml(){
  if(!_oweOpen)_oweOpen=new Set([_oweGames()[0].rollcall_id]);
  return _oweGames().map((g,i)=>`<details class="dues-owe-game" data-game="${g.rollcall_id}"${_oweOpen.has(g.rollcall_id)?" open":""}><summary><b>${esc(g.on)}</b><span class="dues-owes">${esc(_money(g.amount))} · ${g.people.length} ${g.people.length===1?"person":"people"}</span></summary>`+
    g.people.map((p,j)=>`<div class="dues-todo-row"><div><b>${esc(p.name)}</b><div class="dues-owes">${esc(_money(p.amount))}</div>${p.fines?`<div class="dues-settings-sub">${p.share?`Game ${esc(_money(p.share))} + penalty ${esc(_money(p.fines))}`:"Penalty"}</div>`:""}</div><button class="btn btn-secondary dues-game-paid" data-g="${i}" data-p="${j}" aria-label="Mark paid: ${esc(p.name)}, ${esc(g.on)}">Mark paid</button></div>`).join("")+`</details>`).join("");
}
window.duesTab=function(name){
  _duesTab=name;
  document.querySelectorAll("#dues-tabs button").forEach(b=>b.setAttribute("aria-selected",String(b.dataset.tab===name)));
  document.querySelectorAll("#dues-admin-body .dues-pane").forEach(p=>p.classList.toggle("hidden",p.dataset.pane!==name));
};
window.settleThis=async function(id){
  duesTab("close");
  if(id!==_settleSel)await _pickGame(id);
};
function renderTodo(){
  const el=document.getElementById("dues-todo-body");
  if(!el||!_settleLoaded)return;
  const owe=((_duesSummaryData&&_duesSummaryData.balances)||[]).filter(b=>b.balance>0).sort((a,b)=>b.balance-a.balance);
  const ahead=((_duesSummaryData&&_duesSummaryData.balances)||[]).filter(b=>b.balance<0);
  const n=_settleGames.length,byGame=_oweBy==="game"&&_oweGames().length>0;
  const badge=document.getElementById("dues-todo-n");
  if(badge)badge.textContent=n?` (${n})`:"";
  const jump=document.getElementById("dues-jump");
  if(jump)jump.textContent="⚙️ Manage dues"+(n?` · ${n} to settle`:"")+" ↓";
  el.innerHTML=
    (n?`<div class="dues-lbl">Games to settle</div>`+_settleGames.map(g=>`<div class="dues-todo-row"><div><b>${esc(g.title)}</b><div class="dues-settings-sub">${esc((g.ended_at||"").slice(0,10))}${g.ground_cost?" · "+esc(_money(g.ground_cost)):" · no cost yet"}</div></div><button class="btn btn-primary" data-on-click="settleThis" data-args="${rcArgs(g.rollcall_id)}">Settle</button></div>`).join("")
      :`<p class="dues-done">✅ Every ended game is settled</p>`)+
    (owe.length?`<div class="dues-lbl dues-set-h">Not paid yet: ${owe.length} ${owe.length===1?"person":"people"}, ${esc(_money(owe.reduce((t,b)=>t+b.balance,0)))}</div>`+
      (_oweGames().length?`<div class="dues-owe-by" id="dues-owe-by" role="group" aria-label="Show who owes">${[["person","By person"],["game","By game"]].map(([v,l])=>`<button type="button" data-v="${v}" aria-pressed="${byGame===(v==="game")}" data-on-click="oweBy" data-args="${rcArgs(v)}">${l}</button>`).join("")}</div>`:"")+
      (byGame?_oweGamesHtml():owe.map((b,i)=>`<div class="dues-todo-row"><div><b>${esc(b.label||b.member_name)}</b><div class="dues-owes">${esc(_money(b.balance))}</div></div><button class="btn btn-secondary dues-todo-paid" data-i="${i}">Mark paid</button></div>`).join(""))+
      `<button class="btn btn-secondary dues-wide" data-on-click="remindDuesNow">🔔 Remind everyone who owes</button>`
      :`<p class="dues-done">✅ Everyone has paid</p>`)+
    (ahead.length?`<p class="dues-settings-sub">In credit: ${ahead.map(b=>`${esc(b.label||b.member_name)} ${esc(_money(-b.balance))}`).join(", ")}. See Money for why.</p>`:"");
  el.querySelectorAll(".dues-todo-paid").forEach(b=>b.addEventListener("click",()=>openMarkPaid(owe[+b.dataset.i])));
  el.querySelectorAll(".dues-game-paid").forEach(b=>b.addEventListener("click",()=>{const g=_oweGames()[+b.dataset.g],p=g.people[+b.dataset.p];openMarkPaid({...p,balance:p.amount},g);}));
  el.querySelectorAll(".dues-owe-game").forEach(d=>d.addEventListener("toggle",()=>_oweOpen[d.open?"add":"delete"](+d.dataset.game)));
}

function renderAdminDues(){
  duesTab(_duesTab);
  renderTodo();
  renderBalancesTable();
  renderCloseGame();
  renderFundAdmin();
  renderSettingsAdmin();
}

function renderBalancesTable(){
  const el=document.getElementById("dues-balances-body");
  if(!el)return;
  const balances=(_duesSummaryData&&_duesSummaryData.balances)||[];
  if(!balances.length){el.innerHTML=`<p class="dues-ledger-empty">No dues entries yet.</p>`;return;}
  const sorted=[...balances].sort((a,b)=>b.balance-a.balance);
  const rows=sorted.map((b,i)=>{
    const cls=b.balance>0?"owed":"settled";
    const label=b.balance>0?_money(b.balance):b.balance<0?`${_money(Math.abs(b.balance))} in credit`:"Settled";
    const paid=b.balance>0?`<button class="mark-paid-btn" data-i="${i}">Mark paid</button>`:"";
    return `<tr><td>${esc(b.label||b.member_name)}${b.balance<0&&b.why?`<div class="dues-settings-sub">${esc(b.why)}</div>`:""}</td><td class="${cls}">${esc(label)}</td><td class="dues-row-acts">${paid}<button class="dues-more-btn" data-i="${i}" aria-label="More actions for ${esc(b.label||b.member_name)}">⋯</button></td></tr>
      <tr class="dues-more-row hidden" id="dues-more-${i}"><td colspan="3">
        ${b.balance>0?`<button class="btn btn-secondary dues-act" data-act="waive" data-i="${i}">🕊 Waive</button>`:""}
        ${b.balance<0?`<button class="btn btn-secondary dues-act" data-act="payback" data-i="${i}">💸 Paid back</button>`:""}
        <button class="btn btn-secondary dues-act" data-act="adjust" data-i="${i}">🧾 Adjust</button>
        <button class="btn btn-secondary dues-act" data-act="reimburse" data-i="${i}">💸 Reimburse</button>
      </td></tr>`;
  }).join("");
  el.innerHTML=`<table class="dues-tbl"><thead><tr><th>Member</th><th>Balance</th><th></th></tr></thead><tbody>${rows}</tbody></table>`;
  el.querySelectorAll(".mark-paid-btn").forEach(btn=>btn.addEventListener("click",()=>openMarkPaid(sorted[+btn.dataset.i])));
  el.querySelectorAll(".dues-more-btn").forEach(btn=>btn.addEventListener("click",()=>{
    document.getElementById(`dues-more-${btn.dataset.i}`)?.classList.toggle("hidden");
  }));
  el.querySelectorAll(".dues-act").forEach(btn=>btn.addEventListener("click",()=>openDuesAction(btn.dataset.act,sorted[+btn.dataset.i])));
}

// The member a balances-row action is for: their id (or guest name), so the
// server never has to guess between two people with the same first name.
function _who(b){return b.user_id!=null?{member_name:b.member_name,user_id:b.user_id}:{member_name:b.member_name,proxy_name:b.member_name};}

function _amountOrThrow(val,{signed=false}={}){
  const typed=_moneyIn(String(val||"").replace(/^[−–]/,"-"));
  if(isNaN(typed)||typed===0||(!signed&&typed<0))
    throw new Error(signed?"Enter an amount, + to add or − to credit (e.g. 200 or -200).":(_cur.decimals?`Enter an amount like ${_cur.symbol}12.50.`:"Enter a whole amount."));
  return typed;
}

window.openDuesAction=function(act,b){
  const name=b.label||b.member_name;
  const cfg={
    waive:{title:`Waive — ${name}`,sub:`Amount to forgive (${_cur.symbol.trim()}):`,def:b.balance>0?_moneyNum(b.balance):"",path:"/waive",ok:"🕊 Waived"},
    payback:{title:`Paid back — ${name}`,sub:`They are ${_money(Math.abs(b.balance))} in credit, and it comes off their next game by itself. Only record this if they got the money back (${_cur.symbol.trim()}):`,def:_moneyNum(Math.abs(b.balance)),path:"/pay-back",ok:"💸 Paid back",noReason:true},
    adjust:{title:`Adjust — ${name}`,sub:`Amount: positive adds to what they owe, negative credits them (${_cur.symbol.trim()}).`,def:"",path:"/adjust",ok:"🧾 Adjusted",signed:true},
    reimburse:{title:`Reimburse — ${name}`,sub:`Amount you owe them back (${_cur.symbol.trim()}):`,def:"",path:"/reimburse",ok:"💸 Reimbursed"},
  }[act];
  if(!cfg)return;
  _showDuesModal(cfg.title,cfg.sub,cfg.def,async(val,reason)=>{
    const amount=_amountOrThrow(val,{signed:!!cfg.signed});
    if(act==="waive"&&amount>b.balance)throw new Error(`${name} only owes ${_money(b.balance)}.`);
    await _duesPost(cfg.path,{..._who(b),amount,reason:reason||""});
    toast(`${cfg.ok}: ${name}`,2500);
    await refreshDues();
  },{reason:!cfg.noReason});
};

// ── Settle a game (by id) ─────────────────────────────────────────────────
// Players (and who was late) → cost and collector → check the sums → settle.
// Every call names the game by id, so an open rollcall is never touched from
// here. What's picked or typed is a draft until Next saves it: once, and only
// what changed. Penalties are posted to the group, in one message.
let _settleGames=[],_settleSel=null,_settleGame=null,_settleClosures=[],_settleLoaded=false;
let _settleStep=0,_settleDraft={};
const _SETTLE_STEPS=["Players","Cost","Check"];

async function loadSettle(){
  try{
    const[g,c]=await Promise.all([_duesGet("/unsettled"),_duesGet("/closures").catch(()=>({closures:[]}))]);
    _settleGames=g.games||[];_settleClosures=c.closures||[];
    if(!_settleGames.some(x=>x.rollcall_id===_settleSel)){
      _settleSel=_settleGames.length?_settleGames[0].rollcall_id:null;
      _settleStep=0;_settleDraft={};_penSet={};
    }
    _settleGame=_settleSel!=null?await _loadGame():null;
  }catch(e){console.warn("settle load:",e.message);_settleGame=null;}
  _settleLoaded=true;
  renderCloseGame();
  renderTodo();
  renderPastGames();
}
// Nobody picked: with turns on, the server picks the next one when it settles.
const _noCollector=p=>!p.players.some(x=>x.user_id>0)?"nobody: only guests played, so pay the group":_duesSettings&&_duesSettings.collector_rotation?"the next player in turn":"the group";
const _draftSubsidy=()=>Math.max(0,_moneyIn(_settleDraft.subsidy||0)||0);
const _loadGame=()=>_duesGet(`/game/${_settleSel}`,_draftSubsidy()?{subsidy:_draftSubsidy()}:{});
async function _pickGame(id){
  _settleSel=id;_settleStep=0;_settleDraft={};_penSet={};
  try{_settleGame=await _loadGame();}catch(e){_settleGame=null;toast(e.message,3500);}
  renderCloseGame();
}

function renderCloseGame(){
  const el=document.getElementById("dues-close-body");
  if(!el)return;
  if(!_settleLoaded){el.innerHTML=`<p class="dues-ledger-empty">Loading…</p>`;return;}
  if(!_settleGames.length){
    el.innerHTML=`<p class="dues-done">✅ Nothing to settle</p><p class="dues-ledger-empty">A game shows up here when its rollcall ends.</p>`;
    return;
  }
  el.innerHTML=(_settleGames.length>1
    ?`<label class="dues-lbl" for="settle-game">Game</label><select id="settle-game" class="dues-select dues-full" data-on-change="pickSettleGame">`+
      _settleGames.map(g=>`<option value="${g.rollcall_id}"${g.rollcall_id===_settleSel?" selected":""}>${esc(g.title)}${g.ended_at?" — "+esc(g.ended_at.slice(0,10)):""}</option>`).join("")+`</select>`
    :`<div class="dues-game-t">${esc(_settleGames[0].title)}</div>`)+_settleGameHtml(_settleGame);
}
function renderPastGames(){
  const el=document.getElementById("dues-past-body");
  if(!el)return;
  el.innerHTML=_settleClosures.length?_settleClosures.map(c=>`<div class="dues-past"><b>${esc(c.title)}</b><div class="dues-settings-sub">${esc((c.closed_at||"").slice(0,10))} · ${c.in_count} × ${esc(_money(c.per_head))}${c.collector_name?` · ${esc(c.collector_name)} collected`:""}${c.paid_to?` · ${esc(c.paid_to)}`:""}</div><div class="dues-game-acts"><button class="btn btn-secondary dues-addto" data-id="${c.rollcall_id}" data-title="${esc(c.title)}">➕ Add player</button><button class="btn btn-secondary dues-reverse" data-id="${c.rollcall_id}" data-title="${esc(c.title)}">↩ Reverse</button></div></div>`).join("")
    :`<p class="dues-ledger-empty">No settled games yet.</p>`;
  el.querySelectorAll(".dues-reverse").forEach(b=>b.addEventListener("click",()=>reverseGame(+b.dataset.id,b.dataset.title)));
  el.querySelectorAll(".dues-addto").forEach(b=>b.addEventListener("click",()=>addToGame(+b.dataset.id,b.dataset.title)));
}

function _settleGameHtml(p){
  if(!p)return `<p class="dues-ledger-empty">Couldn't load that game. Refresh to try again.</p>`;
  if(!p.in_count){
    return `<div class="dues-hint">Nobody was IN for this game, so there's nothing to split.</div>
      ${_playedHtml(p)}
      <button class="btn btn-secondary dues-wide" data-on-click="dismissSettleGame">🗑 Take it off the list</button>`;
  }
  if(p.needs_fee&&_settleStep>1)_settleStep=1;
  const s=_settleStep;
  const body=[_stepPlayers,_stepCost,_stepCheck][s](p);
  return `<ol class="dues-steps">${_SETTLE_STEPS.map((t,i)=>`<li${i===s?' aria-current="step"':i<s?' class="done"':""}><span>${i<s?"✓":i+1}</span>${t}</li>`).join("")}</ol>
    <div class="dues-stepbody">${body}</div>
    <div class="dues-nav">${s?`<button class="btn btn-secondary" data-on-click="settleBack">Back</button>`:""}${s<2
      ?`<button class="btn btn-primary" id="settle-next" data-on-click="settleNext">Next: ${_SETTLE_STEPS[s+1].toLowerCase()}</button>`
      :`<button class="btn btn-primary" data-on-click="doCloseGame">Settle game</button>`}</div>`;
}
// Who played, and who was late: everyone once, as small buttons. Pick a
// penalty, tap the names; Next saves them all in one go (one group post).
let _penSet={},_penTier=null;           // not saved yet: person → penalty name, "" = none
const _penKey=x=>x.user_id!=null?`u${x.user_id}`:`p${(x.member_name||"").toLowerCase()}`;
const _penHas=(p,pl)=>(p.penalties||[]).filter(x=>_samePerson(x,pl)).map(x=>x.tier);
const _penNow=(p,pl)=>_penKey(pl) in _penSet?_penSet[_penKey(pl)]:_penHas(p,pl)[0]||"";
const _penChanged=p=>_penPeople(p).filter(pl=>{
  const has=_penHas(p,pl),want=_penSet[_penKey(pl)];
  return want!==undefined&&(want?!(has.length===1&&has[0]===want):has.length>0);
});
// Someone in a picker: a guest says so, once ("Amit (guest)").
function _named(o){const n=o.label||o.member_name;return o.guest&&!n.endsWith(" (guest)")?n+" (guest)":n;}
// People who came along without voting: they played, so they share the cost.
function _playedHtml(p){
  const came=p.players.filter(x=>x.came);
  return `<div class="dues-lbl">Played without voting</div>`+(came.length?`<div class="dues-chips">${came.map(x=>`<button class="dues-chip" data-on-click="removePlayer" data-args="${rcArgs(x.came)}" aria-label="Take ${esc(x.label||x.member_name)} off">${esc(x.label||x.member_name)} played too ✕</button>`).join("")}</div>`:"")+
    `<select id="played-add" class="dues-select dues-full" aria-label="Someone else played" data-on-change="addPlayer"><option value="">➕ Someone else played…</option><option value="new">✏️ Someone new…</option>${
      (p.others||[]).map((o,i)=>`<option value="${i}">${esc(_named(o))}</option>`).join("")}</select>`;
}
async function _changePlayers(path,body,said){
  const p=_settleGame;
  try{
    const r=await _duesPost(`/game/${p.rollcall_id}/${path}`,body);
    toast(said(r),2800);
  }catch(e){toast(e.message,4500);}
  // Ticks not saved yet are kept: only the players are read again.
  try{if(_settleGame===p)_settleGame=await _loadGame();}catch(e){console.warn("players:",e.message);}
  renderCloseGame();
}
window.addPlayer=async function(){
  const p=_settleGame,v=document.getElementById("played-add")?.value;
  if(!p||!v)return;
  const said=r=>`➕ ${r.name} played: ${r.in_count} players now`;
  if(v!=="new"){const o=p.others[+v];if(o)await _changePlayers("player",_who(o),said);return;}
  document.getElementById("played-add").value="";
  _showDuesModal("Who else played?","Their name, or a member's @username. They share the ground cost.","",async name=>{
    if(!(name||"").trim())throw new Error("Enter their name.");
    const r=await _duesPost(`/game/${p.rollcall_id}/player`,{new_name:name.trim()});
    toast(said(r),2800);
    if(_settleGame===p)_settleGame=await _loadGame();
    renderCloseGame();
  },{confirmLabel:"Add",text:true});
};
window.removePlayer=function(key){return _changePlayers("player/remove",{key},r=>`↩ ${r.name} taken off: ${r.in_count} players now`);};
function _stepPlayers(p){
  const intro=`<div class="dues-lbl">${p.in_count} played, and share the cost</div>`;
  const foot=_playedHtml(p);
  if(!(p.tiers&&p.tiers.length))
    return intro+`<ul class="dues-names">${p.players.map(x=>`<li>${esc(x.label||x.member_name)}</li>`).join("")}</ul>
      <p class="dues-settings-sub">To charge for being late, add a penalty in Settings.</p>`+foot;
  if(!p.tiers.some(t=>t.name===_penTier))_penTier=p.tiers[0].name;
  const people=_penPeople(p),n=_penChanged(p).length;
  const more=(p.others||[]).filter(o=>!people.some(x=>_samePerson(x,o)));
  const tier=t=>p.tiers.find(x=>x.name===t);
  return (p.review_open?`<div class="dues-hint">👻 The no-show review for this game is still open. A no-show marked here counts there too.</div>`:"")+intro+
    `<p class="dues-settings-sub">Anyone late or a no-show? Pick a penalty, then tap the names. If not, carry on.</p>
    <div class="dues-tiers" role="radiogroup" aria-label="Penalty">${p.tiers.map((t,i)=>`<button role="radio" aria-checked="${t.name===_penTier}" class="dues-tier${t.is_ditch?" ditch":""}" data-on-click="pickPenTier" data-args="[${i}]">${esc(t.name)} <b>${esc(_money(t.amount))}</b></button>`).join("")}</div>
    <div class="dues-chips">${people.map((pl,i)=>{const has=_penNow(p,pl),t=tier(has);
      return `<button class="dues-chip${has?(t&&t.is_ditch?" ditch":" late"):""}" aria-pressed="${!!has}" data-on-click="togglePen" data-args="[${i}]">${esc(pl.label||pl.member_name)}${pl.added?" ➕":""}${has?` <b>${esc(t?_money(t.amount):has)}</b>`:""}</button>`;}).join("")}</div>`+
    (more.length?`<select id="pen-add" class="dues-select dues-full" aria-label="A penalty for someone who didn't play" data-on-change="addPenaltyPerson"><option value="">⚠️ Penalty for someone who didn't play…</option>${
      more.map(o=>`<option value="${(p.others||[]).indexOf(o)}">${esc(_named(o))}</option>`).join("")}</select>`:"")+
    (n?`<p class="dues-settings-sub">${n} change${n===1?"":"s"}, saved when you tap Next.</p>`:"")+foot;
}
window.pickPenTier=function(i){const t=_settleGame&&_settleGame.tiers[i];if(t){_penTier=t.name;renderCloseGame();}};
window.togglePen=function(i){
  const p=_settleGame,pl=p&&_penPeople(p)[i];
  if(!pl||!_penTier)return;
  _penSet[_penKey(pl)]=_penNow(p,pl)===_penTier?"":_penTier;
  renderCloseGame();
};
async function _savePenalties(p){
  const people=_penChanged(p);
  if(!people.length)return;
  const r=await _duesPost(`/game/${p.rollcall_id}/penalties`,{people:people.map(pl=>({
    ...(pl.user_id!=null?{user_id:pl.user_id}:{proxy_name:pl.member_name}),tier_name:_penSet[_penKey(pl)]||null}))});
  _penSet={};
  if(r&&r.errors&&r.errors.length)toast("⚠️ "+r.errors.join(" · "),6000);
  _settleGame=await _loadGame();
  _duesSummaryData=await _duesGet("/summary");renderBalancesTable();renderTodo();
}
function _stepCost(p){
  const d=_settleDraft,sym=esc(_cur.symbol.trim());
  const col=d.collector!=null?+d.collector:p.collector_uid;
  const paid=d.paid!=null?d.paid==="1":p.collector_paid_ground;
  const can=p.players.filter(x=>x.user_id!=null);
  // The collector may have dropped out of the IN list since being picked.
  if(p.collector_uid!=null&&!can.some(x=>x.user_id===p.collector_uid))can.push({user_id:p.collector_uid,member_name:p.collector_name});
  return `<label class="dues-lbl" for="settle-fee">What did the ground cost? (${sym})</label>
    <input id="settle-fee" class="dues-field" type="text" inputmode="decimal" placeholder="e.g. 1200" value="${esc(d.fee!=null?d.fee:p.ground_cost?_moneyNum(p.ground_cost):"")}" data-on-input="settleTyped"/>
    ${p.fund_balance>0?`<label class="dues-lbl" for="close-subsidy">Paid from ${_FUND} (${sym}, optional)</label>
    <input id="close-subsidy" class="dues-field" type="text" inputmode="decimal" placeholder="0" value="${esc(d.subsidy||"")}" data-on-input="settleTyped"/>
    <p class="dues-settings-sub">${_FUND}: ${esc(_money(p.fund_balance))}.</p>`:""}
    ${can.length?`<label class="dues-lbl" for="settle-collector">Who collects the money?</label>
    <select id="settle-collector" class="dues-select dues-full" data-on-change="pickCollector">${p.collector_uid!=null?"":`<option value="">${_duesSettings&&_duesSettings.collector_rotation?"Next in turn":"Nobody: pay the group"}</option>`}${can.map(x=>`<option value="${x.user_id}"${x.user_id===col?" selected":""}>${esc(x.label||x.member_name)}</option>`).join("")}</select>
    <label class="dues-check" for="settle-col-paid"><input id="settle-col-paid" type="checkbox"${paid?" checked":""} data-on-change="settleTyped"/> The collector also paid the ground</label>
    ${col&&_upiOk()?`<label class="dues-lbl" for="settle-col-upi">Their UPI (players pay the ground share here)</label>
    <input id="settle-col-upi" class="dues-field" type="text" autocapitalize="off" autocomplete="off" spellcheck="false" placeholder="${col===p.collector_uid?`empty: ${esc((_duesSettings&&_duesSettings.upi_vpa)||"the group's address")}`:"empty: the one they used last time"}" value="${esc(d.upi!=null?d.upi:col===p.collector_uid?p.collector_upi||"":"")}" data-on-input="settleTyped"/>`:""}`:`<p class="dues-settings-sub">Only a group member who played can collect, and only guests played. Players pay the group.</p>`}
    ${_moneyGoes(p.pay_to,true)}`;
}
// Where each part is paid: one line when it is all one address.
function _moneyGoes(to,finesOnly){
  if(!to)return"";
  if(finesOnly)return to.fund?`<p class="dues-settings-sub">Fines are separate: they go to ${_FUND}, ${esc(to.fund)}.</p>`:"";
  const row=(a,b)=>`<div class="dues-close-preview-row"><span>${a}</span><span>${esc(b)}</span></div>`;
  if(to.game===to.fund&&!to.own)return row("Pay ground share and fines to",to.game||"no address yet: add one in Settings");
  return row("Pay ground share to",to.game||"no address yet")+row("Pay fines to",to.fund?_FUND+" · "+to.fund:"no address yet");
}
// ₹1200 ÷ 7, before rounding: "171.4285…"
function _rawShare(net,n){
  const v=net/n/10**_cur.decimals,t=Math.floor(v*1e4+1e-6)/1e4;
  return _cur.symbol+t+(Math.abs(v-t)>1e-7?"…":"");
}
function _stepCheck(p){
  const net=p.ground_cost-p.subsidy,total=p.per_head*p.in_count,pen=p.penalties||[];
  const row=(a,b,c="")=>`<div class="dues-close-preview-row ${c}"><span>${a}</span><span>${b}</span></div>`;
  return `<div class="dues-close-preview">
      ${row("Ground cost",esc(_money(p.ground_cost)))}
      ${p.subsidy?row("From "+_FUND,"−"+esc(_money(p.subsidy)))+row("Left to share",esc(_money(net))):""}
      ${row(`${esc(_money(net))} ÷ ${p.in_count} players`,esc(_rawShare(net,p.in_count)))}
      ${row("Each player pays",`<span id="preview-per-head">${esc(_money(p.per_head))}</span>`,"total")}
      ${p.remainder?row(`${p.in_count} × ${esc(_money(p.per_head))} = ${esc(_money(total))}`,`${esc(_money(p.remainder))} to ${_FUND}`,"note"):""}
    </div>
    <div class="dues-close-preview">
      ${row("Collector",p.collector_name?esc(p.collector_name):_noCollector(p))}
      ${_moneyGoes(p.pay_to)}
      ${p.collector_name&&p.collector_paid_ground?row(`${esc(p.collector_name)} paid the ground`,`credited ${esc(_money(p.ground_cost))}`):""}
      ${pen.length?row("Penalties, already charged",esc(_money(pen.reduce((t,x)=>t+x.amount,0))))+pen.map(x=>row(`${esc(x.label||x.member_name)} · ${esc(x.tier)}`,esc(_money(x.amount)),"note")).join(""):row("Penalties","none")}
      ${row(_FUND+" after this",esc(_money(p.fund_balance-p.subsidy+p.remainder)))}
    </div>
    <p class="dues-settings-sub">The result is posted in the group. You can reverse it later under Money.</p>`;
}
window.settleTyped=function(){
  const v=id=>document.getElementById(id);
  _settleDraft={fee:v("settle-fee")?.value,subsidy:v("close-subsidy")?.value||"",collector:v("settle-collector")?.value??null,
    paid:v("settle-col-paid")?(v("settle-col-paid").checked?"1":"0"):null,upi:v("settle-col-upi")?v("settle-col-upi").value.trim():null};
};
// Someone else collects: the address in the box was not theirs.
window.pickCollector=function(){settleTyped();_settleDraft.upi=null;_settleDraft.paid="0";renderCloseGame();};
function _settleTop(){document.getElementById("dues-close-body")?.scrollIntoView({block:"nearest"});}
window.settleBack=function(){if(_settleStep){_settleStep--;renderCloseGame();_settleTop();}};
window.settleNext=async function(){
  const p=_settleGame,btn=document.getElementById("settle-next");
  if(!p||!btn||btn.disabled)return;
  btn.disabled=true;
  try{await (_settleStep?_saveCost:_savePenalties)(p);_settleStep++;}
  catch(e){toast(e.message||"Couldn't save.",4500);}
  renderCloseGame();_settleTop();
};
async function _saveCost(p){
  settleTyped();
  const d=_settleDraft,fee=_moneyIn(d.fee||"");
  if(isNaN(fee)||fee<=0)throw new Error("Enter what the ground cost.");
  const sub=d.subsidy?_moneyIn(d.subsidy):0,most=Math.max(0,Math.min(fee,p.fund_balance));
  if(isNaN(sub)||sub<0||sub>most)throw new Error(`From ${_FUND}: enter 0 to ${_money(most)}.`);
  const col=d.collector?+d.collector:null,paid=d.paid==="1";
  if(paid&&col==null)throw new Error("Pick who collects, or untick “also paid the ground”.");
  if(fee!==p.ground_cost)await _duesPost(`/game/${p.rollcall_id}/fee`,{fee:String(_moneyNum(fee))});
  const same=col===p.collector_uid,upi=d.upi!=null&&(same?d.upi!==(p.collector_upi||""):!!d.upi)?d.upi:null;
  if(col!=null&&(!same||paid!==!!p.collector_paid_ground||upi!=null))
    await _duesPost(`/game/${p.rollcall_id}/collector`,{user_id:col,paid_ground:paid,...(upi!=null?{upi}:{})});
  _settleGame=await _loadGame();         // the server's sums, never the page's
}

window.pickSettleGame=async function(){
  const v=+document.getElementById("settle-game")?.value;
  if(v)await _pickGame(v);
};

window.dismissSettleGame=async function(){
  const p=_settleGame;if(!p)return;
  try{await _duesPost(`/game/${p.rollcall_id}/dismiss`,{});toast("🗑 Taken off the list",2200);await loadSettle();}
  catch(e){toast(e.message,4000);}
};

// Who the penalty list shows: the players who were IN, anyone already
// charged, and whoever the admin added (kept per game until it's settled).
let _penAdded={};
function _samePerson(a,b){
  return a.user_id!=null||b.user_id!=null?a.user_id===b.user_id
    :(a.member_name||"").toLowerCase()===(b.member_name||"").toLowerCase();
}
function _penPeople(p){
  const out=p.players.slice();
  for(const x of[...(p.penalties||[]),...(_penAdded[p.rollcall_id]||[])])
    if(!out.some(y=>_samePerson(x,y)))out.push({user_id:x.user_id,member_name:x.member_name,label:x.label,added:true});
  return out;
}
window.addPenaltyPerson=function(){
  const p=_settleGame;const v=document.getElementById("pen-add")?.value;
  const o=p&&v!==""&&(p.others||[])[+v];
  if(!o)return;
  (_penAdded[p.rollcall_id]=_penAdded[p.rollcall_id]||[]).push(o);
  _penSet[_penKey(o)]=_penTier;           // adding them was the point
  renderCloseGame();
};
window.doCloseGame=async function(){
  if(!_idToken){toast("Sign in first (top right) — with Telegram or email.",3000);return;}
  const p=_settleGame;if(!p||p.needs_fee)return;
  _showDuesModal(
    `Settle ${p.title}?`,
    `${p.in_count} players are charged ${_money(p.per_head)} each.${p.subsidy?` ${_money(p.subsidy)} comes from ${_FUND}.`:""}`,
    "",
    async()=>{
      await _duesPost("/close-game",{rollcall_id:p.rollcall_id,subsidy:p.subsidy,per_head:p.per_head})
        .catch(async e=>{await loadSettle();throw e;});         // show what it is now
      toast("✅ Game settled",2500);
      _settleStep=0;_settleDraft={};_penSet={};
      await refreshDues();
      duesTab("todo");
    },
    {confirmLabel:"Settle",hideInput:true}
  );
};

// Someone who played but wasn't IN when the game was settled.
window.addToGame=async function(id,title){
  let d;
  try{d=await _duesGet(`/game/${id}/addable`);}catch(e){toast(e.message,4000);return;}
  _showDuesModal(`Add a player — ${title}`,`They are charged ${_money(d.per_head)}, the same as everyone else. The others keep their share; to split it again, reverse the game and settle it.`,"",async name=>{
    const o=d.people[+_duesModalChoice()],fresh=(name||"").trim();
    if(!fresh&&!o)throw new Error("Enter their name.");
    const r=await _duesPost("/add-adhoc",fresh?{member_name:fresh,new_name:fresh,rollcall_id:id}:{..._who(o),rollcall_id:id});
    toast(`➕ ${r.label||r.member_name} charged ${_money(d.per_head)}`,2800);
    await refreshDues();
  },{text:true,placeholder:"Someone new? Type their name",confirmLabel:"Charge",choice:d.people.length?{label:"Who played?",options:d.people.map((o,i)=>[String(i),o.label||o.member_name])}:null});
};

window.reverseGame=function(id,title){
  _showDuesModal(`Reverse ${title}?`,"Everyone's share of this game comes off, and so does the collector's credit. Whoever already paid is in credit until you settle it again. Penalties stay.","",async()=>{
    await _duesPost("/cancel-game",{rollcall_id:id});
    toast("↩ Reversed",2500);
    await refreshDues();
  },{confirmLabel:"Reverse",hideInput:true});
};

// g: for that game only (from the list by game).
window.openMarkPaid=async function(b,g){
  const name=b.label||b.name||b.member_name,amount=b.balance;   // the label tells namesakes apart
  // Who got the money: it comes off what the group owes that collector.
  let who=null,extraOk=null,mine=b.user_id!=null&&b.user_id===_verifiedUserId;
  try{
    const payees=g?b.to:(await _duesGet("/payees",b.user_id!=null?{user_id:b.user_id}:{proxy_name:b.member_name})).payees;
    mine=mine||payees.some(p=>p.receiver_uid===_verifiedUserId);   // it changes what the admin owes too
    const col=payees.filter(p=>p.receiver_uid!=null);
    // Only the fund left: one line, nothing to choose, but it says where it goes.
    who=[["",payees.map(p=>`${_money(p.amount)} to ${p.receiver_name||_FUND}`).join(" + ")||`To ${_FUND}`]];
    if(col.length)who=[...who,
      ...(payees.length>1?col.map(p=>[String(p.receiver_uid),`All to ${p.receiver_name}`]):[]),["fund",payees.length>1?`All to ${_FUND}`:`To ${_FUND}`]];
  }catch(e){toast(e.message,4000);return;}
  _showDuesModal(
    `Mark paid — ${name}`,
    `${g?`For ${g.on}. `:""}Amount (${_cur.symbol.trim()}):`,
    _moneyNum(amount),
    async(val)=>{
      const typed=_moneyIn(val);
      if(isNaN(typed)||typed<=0)throw new Error(_cur.decimals?`Enter an amount like ${_cur.symbol}12.50.`:"Enter a whole amount.");
      const amt=typed;
      if(g&&amt>amount)throw new Error(`${name} owes ${_money(amount)} for this game. If they paid for more, use "By person".`);
      // More than they owe is nearly always a slip: say so once, then allow it.
      if(amt>amount&&extraOk!==amt){extraOk=amt;throw new Error(`That's ${_money(amt-amount)} more than ${name} owes. If they paid in advance, tap Confirm again.`);}
      await fetch(`${DUES_API}/mark-paid`,{
        method:"POST",headers:_duesHeaders(),
        body:JSON.stringify({id_token:_idToken,..._who(b),amount:amt,...(g?{game:g.rollcall_id,shown:amount}:{}),...(amt>amount?{allow_extra:true}:{}),
          ...(who&&_duesModalChoice()?{receiver:/^(fund|x.*)$/.test(_duesModalChoice())?_duesModalChoice():+_duesModalChoice()}:{})}),
        signal:AbortSignal.timeout(12000),
      }).then(r=>{if(!r.ok)return r.json().then(d=>{throw new Error(d.detail||"Failed");});})
      .catch(e=>{refreshDues({paid:true,mine});throw e;});     // refused or no answer: show what it is now
      toast(`✅ ${_money(amt)} recorded for ${name}`,2800);
      await refreshDues({paid:true,mine});
    },
    {choice:who&&{label:"Who received it?",options:who}}
  );
};

function renderFundAdmin(){
  const el=document.getElementById("dues-fund-admin-body");
  if(!el)return;
  const bal=(_duesSummaryData&&_duesSummaryData.fund_balance)||0;
  const sym=esc(_cur.symbol.trim());
  el.innerHTML=`
    <div class="dues-fund-stat"><div class="dues-fund-stat-val">${esc(_money(bal))}</div><div class="dues-fund-stat-lbl">Treasury Fund Balance</div></div>
    <details class="dues-step"><summary>➖ Record an expense</summary><div class="dues-fund-form">
      <input id="fund-exp-amount" type="text" inputmode="decimal" aria-label="Expense amount" placeholder="Amount (${sym})"/>
      <input id="fund-exp-desc" type="text" aria-label="What it was for" placeholder="What for? e.g. shuttlecocks"/>
      <button class="btn btn-secondary dues-wide" data-on-click="doLogExpense">Save expense</button>
    </div></details>
    <details class="dues-step"><summary>➕ Add money</summary><div class="dues-fund-form">
      <input id="fund-top-amount" type="text" inputmode="decimal" aria-label="Amount to add" placeholder="Amount (${sym})"/>
      <input id="fund-top-desc" type="text" aria-label="Note" placeholder="Note (optional)"/>
      <button class="btn btn-primary dues-wide" data-on-click="doFundTopup">Add to fund</button>
    </div></details>
    <div id="fund-history"></div>`;
  _drawFundHistory();
}

const _FUND_LABELS={remainder:"Rounding",rounding:"Rounding",penalty:"Penalty",expense:"Expense",topup:"Top-up",subsidy:"Subsidy",adjustment:"Adjustment",waiver:"Waived"};
function _drawFundHistory(){
  const el=document.getElementById("fund-history");
  if(!el)return;
  if(!_fundTx){el.innerHTML=`<button class="btn btn-secondary dues-wide" data-on-click="loadFundHistory">📜 Fund history</button>`;return;}
  el.innerHTML=(_fundTx.month?`<div class="dues-settings-sub" style="margin-top:14px;white-space:pre-line">${esc(_fundTx.month)}</div>`:"")+`<div class="dues-lbl" style="margin-top:14px">Fund history</div>`+(_fundTx.rows.length?`<table class="dues-ledger-table"><tbody>${
    _fundTx.rows.map(t=>`<tr><td>${esc(t.description||_FUND_LABELS[t.txn_type]||t.txn_type)}<br/><span class="dues-settings-sub">${esc((t.created_at||"").slice(0,10))}${t.description?" · "+esc(_FUND_LABELS[t.txn_type]||t.txn_type):""}</span></td><td class="${t.amount<0?"owed":"credit"}">${t.amount<0?"−":"+"}${esc(_money(Math.abs(t.amount)))}</td></tr>`).join("")}</tbody></table>`
    :`<p class="dues-ledger-empty">Nothing in or out yet.</p>`)+
    (_fundTx.rows.length<_fundTx.total?`<button class="btn btn-secondary dues-wide" data-on-click="loadFundHistory">Show more</button>`:"");
}
window.loadFundHistory=async function(){
  try{
    const d=await _duesGet("/fund/history",{limit:15,offset:_fundTx?_fundTx.rows.length:0});
    _fundTx={rows:[...(_fundTx?_fundTx.rows:[]),...d.transactions],total:d.total,month:_fundTx?_fundTx.month:d.last_month};
    _drawFundHistory();
  }catch(e){toast(e.message,4000);}
};

window.doLogExpense=async function(){
  const amt=_moneyIn(document.getElementById("fund-exp-amount")?.value||"");
  const desc=(document.getElementById("fund-exp-desc")?.value||"").trim();
  if(!amt||amt<=0){toast("Enter a valid amount.",2500);return;}
  if(!desc){toast("Enter a description.",2500);return;}
  try{
    await _duesPost("/fund/expense",{amount:amt,description:desc});
    toast(`✅ Expense ${_money(amt)} logged`,2800);
    document.getElementById("fund-exp-amount").value="";
    document.getElementById("fund-exp-desc").value="";
    await refreshDues();
  }catch(e){toast(e.message||"Failed.",4000);}
};

window.doFundTopup=async function(){
  const amt=_moneyIn(document.getElementById("fund-top-amount")?.value||"");
  const desc=(document.getElementById("fund-top-desc")?.value||"").trim();
  if(!amt||amt<=0){toast("Enter a valid amount.",2500);return;}
  try{
    await _duesPost("/fund/topup",{amount:amt,description:desc});
    toast(`✅ ${_FUND} +${_money(amt)}`,2800);
    document.getElementById("fund-top-amount").value="";
    document.getElementById("fund-top-desc").value="";
    await refreshDues();
  }catch(e){toast(e.message||"Failed.",4000);}
};

function renderSettingsAdmin(){
  const el=document.getElementById("dues-settings-body");
  if(!el||!_duesSettings)return;
  const vpa=_duesSettings.upi_vpa||"";
  _setCurrency(_duesSettings.currency);
  const step=_duesSettings.dues_round_step||10;
  const mode=_duesSettings.dues_self_paid_mode||"auto";
  const codes=_duesSettings.currencies||[_cur.code];
  const row=(label,sub,ctl)=>`<div class="dues-settings-row"><div><div class="dues-settings-label">${label}</div><div class="dues-settings-sub">${sub}</div></div>${ctl}</div>`;
  const tog=(key,on,label)=>`<label class="admin-toggle"><input type="checkbox" id="settings-${key}" aria-label="${label}" ${on?"checked":""} data-on-change="toggleDuesSetting" data-args="${rcArgs(key,RC_CHECKED)}"/><span class="admin-toggle-slider"></span></label>`;
  const upi=_upiOk()?"UPI":"payment details",ph=_upiOk()?"name@bank":"where members pay";
  const tiers=_duesTiers.map((t,i)=>row(esc(t.name),`${esc(_money(t.amount))}${t.is_ditch?" · no-show":t.late_minutes_threshold?` · from ${t.late_minutes_threshold} min late`:""}${t.description?" · "+esc(t.description):""}`,
    `<span class="dues-tier-acts"><button class="btn btn-secondary dues-tier-edit" data-i="${i}" aria-label="Edit ${esc(t.name)}">✏️</button><button class="btn btn-secondary dues-tier-del" data-i="${i}" aria-label="Delete ${esc(t.name)}">🗑</button></span>`)).join("");
  el.innerHTML=`
    <div class="dues-lbl">Where money goes</div>
    ${row(`Game cost (${upi})`,"used when the collector has none",`<input class="dues-settings-input" id="settings-vpa" type="text" aria-label="Where game cost goes" value="${esc(vpa)}" placeholder="${ph}"/>`)}
    ${vpa?`<label class="dues-check"><input id="settings-vpa-all" type="checkbox"/> Use it for games already settled too</label>`:""}
    ${row(`${_FUND}: penalties (${upi})`,"empty: same as game cost",`<input class="dues-settings-input" id="settings-treasury" type="text" aria-label="Where penalties go" value="${esc(_duesSettings.treasury_upi||"")}" placeholder="${ph}"/>`)}
    ${row("Round up to",`each player's share, in ${esc(_cur.symbol.trim())}${_upiOk()?"; 0.01 = exact":_cur.decimals?"":"; 1 = no rounding"}`,`<input class="dues-settings-input" id="settings-step" type="text" inputmode="decimal" aria-label="Round up to" value="${esc(_moneyNum(step))}"/>`)}
    ${row("Currency","only before any money is recorded",`<select class="dues-settings-input" id="settings-currency" aria-label="Currency">${codes.map(c=>`<option value="${esc(c)}"${c===_cur.code?" selected":""}>${esc(c)}</option>`).join("")}</select>`)}
    <button class="btn btn-primary dues-wide" data-on-click="saveSettings">Save</button>

    <div class="dues-lbl dues-set-h">Penalties</div>
    ${tiers||`<p class="dues-ledger-empty">No penalties yet.</p>`}
    <button class="btn btn-secondary dues-wide" data-on-click="editTier" data-args="[-1]">➕ Add a penalty</button>
    <div id="tier-form" class="dues-fund-form hidden">
      <input id="tier-name" type="text" maxlength="40" placeholder="Name, e.g. late15" aria-label="Penalty name"/>
      <input id="tier-amount" type="text" inputmode="decimal" placeholder="Amount (${esc(_cur.symbol.trim())})" aria-label="Penalty amount"/>
      <input id="tier-mins" type="text" inputmode="numeric" placeholder="From how many minutes late (optional)" aria-label="From how many minutes late"/>
      <input id="tier-desc" type="text" maxlength="200" placeholder="Note (optional)" aria-label="Penalty note"/>
      <label class="dues-check"><input id="tier-ditch" type="checkbox"/> This is the no-show penalty</label>
      <button class="btn btn-primary dues-wide" data-on-click="saveTier">Save penalty</button>
    </div>

    <div class="dues-lbl dues-set-h">Reminders</div>
    ${row("Sunday reminder","one group post, Sunday evening, that tags whoever owes",tog("weekly_nudge",_duesSettings.weekly_nudge,"Sunday reminder"))}
    ${row("Sunday balances","post everyone's balance to the group",tog("weekly_report",_duesSettings.weekly_report,"Sunday balances"))}
    <button class="btn btn-secondary dues-wide" data-on-click="remindDuesNow">🔔 Remind everyone who owes now</button>

    <div class="dues-lbl dues-set-h">Collecting</div>
    ${row("Take turns collecting","the next player who is IN collects, unless you pick someone",tog("collector_rotation",_duesSettings.collector_rotation,"Take turns collecting"))}
    ${row("Members can mark themselves paid","off: only admins and collectors can",tog("self-paid",mode==="auto","Members can mark themselves paid"))}

    <div class="dues-lbl dues-set-h">Records</div>
    ${row("Dues record file","every balance and entry in one file, sent with the Sunday dues reminder, so dues survive even if the bot is lost",tog("dues_record",_duesSettings.dues_record!==false,"Dues record file"))}
    ${_duesSettings.dues_record_email==null?"":row("Email me the record","every Sunday, to your linked email",tog("dues_record_email",_duesSettings.dues_record_email,"Email me the record"))}
    <button class="btn btn-secondary dues-wide" data-on-click="exportDues" data-args='["record"]'>⬇️ Download the dues record</button>
    <button class="btn btn-secondary dues-wide" data-on-click="exportDues" data-args='["export"]'>⬇️ Download balances (CSV)</button>
    <details class="dues-step"><summary>📥 Bring in old balances</summary>
      <p class="dues-settings-sub"><b>Dues from before you used RollCall.</b> They are added to what people owe now, so leave out anything already shown here.</p>
      <p class="dues-settings-sub">One person per line: name, amount, reason. Minus means they are owed.</p>
      <label class="dues-lbl" for="import-to">Who gets this money?</label>
      <input id="import-to" class="dues-field" type="text" maxlength="100" autocomplete="off" placeholder="${_FUND}"/>
      <p class="dues-settings-sub">Everyone in the list pays this person: @username, or a name and UPI ID, e.g. Sanat sanat@upi. Empty: ${_FUND}.</p>
      <textarea id="import-text" class="dues-import" rows="5" maxlength="20000" aria-label="Old balances" placeholder="Alice 300 June games&#10;Bob -50 overpaid"></textarea>
      <button class="btn btn-secondary dues-wide" data-on-click="importDues">Check the list</button>
      <div id="import-check" aria-live="polite"></div></details>
    <button class="btn btn-secondary dues-wide" data-on-click="newSeason">🏁 Start a new season</button>
    <button class="btn btn-secondary dues-wide" data-on-click="turnOffDues">⛔ Turn off dues</button>`;
  el.querySelectorAll(".dues-tier-edit").forEach(b=>b.addEventListener("click",()=>editTier(+b.dataset.i)));
  el.querySelectorAll(".dues-tier-del").forEach(b=>b.addEventListener("click",()=>deleteTier(_duesTiers[+b.dataset.i])));
}

let _tierEditing=null;
window.editTier=function(i){
  const t=_duesTiers[i];
  _tierEditing=t?t.name:null;
  const set=(id,v)=>{document.getElementById(id).value=v;};
  set("tier-name",t?t.name:"");set("tier-amount",t?_moneyNum(t.amount):"");
  set("tier-mins",t&&t.late_minutes_threshold||"");set("tier-desc",t&&t.description||"");
  document.getElementById("tier-name").readOnly=!!t;
  const d=document.getElementById("tier-ditch");
  d.checked=!!(t&&t.is_ditch);d.disabled=d.checked;     // moved by ticking another one
  const f=document.getElementById("tier-form");
  f.classList.remove("hidden");f.scrollIntoView({block:"nearest"});
  document.getElementById(t?"tier-amount":"tier-name").focus();
};
async function _reloadTiers(){
  _duesTiers=(await _duesGet("/tiers")).tiers||[];
  renderSettingsAdmin();
  await loadSettle();
}
window.saveTier=async function(){
  const v=id=>(document.getElementById(id)?.value||"").trim();
  const name=v("tier-name").toLowerCase(),mins=v("tier-mins");
  try{
    if(!name)throw new Error("Give the penalty a name.");
    if(name.includes("/"))throw new Error("The name can't contain “/”.");
    if(_tierEditing===null&&_duesTiers.some(t=>t.name===name))throw new Error(`“${name}” already exists. Tap ✏️ to change it.`);
    if(mins&&!/^[1-9]\d{0,3}$/.test(mins))throw new Error("Minutes late must be a whole number.");
    const amount=_amountOrThrow(v("tier-amount"));
    await _duesSend("PUT",`/tiers/${encodeURIComponent(name)}`,{amount,description:v("tier-desc"),
      late_minutes_threshold:mins?+mins:null,is_ditch:document.getElementById("tier-ditch").checked});
    toast(`✅ ${name}: ${_money(amount)}`,2500);
    await _reloadTiers();
  }catch(e){toast(e.message||"Couldn't save.",4000);}
};
window.deleteTier=async function(t){
  if(!t||!await _confirmAction(`Delete the penalty “${t.name}”? Charges already made stay.`))return;
  try{
    const r=await fetch(`${DUES_API}/tiers/${encodeURIComponent(t.name)}`,{method:"DELETE",
      headers:{"X-Identity-Token":_idToken||""},signal:AbortSignal.timeout(12000)});
    if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.detail||"Couldn't delete.");}
    toast(`🗑 ${t.name} deleted`,2500);
    await _reloadTiers();
  }catch(e){toast(e.message,4000);}
};
window.toggleDuesSetting=async function(key,on){
  try{
    await _duesPatch("/settings",key==="self-paid"?{dues_self_paid_mode:on?"auto":"off"}:{[key]:on});
    if(_duesSettings){if(key==="self-paid")_duesSettings.dues_self_paid_mode=on?"auto":"off";else _duesSettings[key]=on;}
    if(key==="self-paid"&&_duesMemberData){_duesMemberData.dues_self_paid_mode=on?"auto":"off";renderMemberDues();}
    toast(on?"On":"Off",1800);
  }catch(e){
    toast(e.message||"Failed.",4000);
    const t=document.getElementById(`settings-${key}`);if(t)t.checked=!on;
  }
};
window.remindDuesNow=async function(){
  if(!await _confirmAction("Remind everyone who owes?\n\nThis posts one message in the group that tags each of them once."))return;
  try{
    const r=await _duesPost("/remind",{});
    toast(r.reminded?`🔔 Reminded ${r.reminded} ${r.reminded===1?"person":"people"}`:"✅ Nobody owes anything",3000);
  }catch(e){toast(e.message,4000);}
};
window.exportDues=async function(what){
  try{
    const r=await fetch(`${DUES_API}/${what}`,{headers:{"X-Identity-Token":_idToken||""},signal:AbortSignal.timeout(20000)});
    if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.detail||"Couldn't download.");}
    const url=URL.createObjectURL(await r.blob()),a=document.createElement("a");
    a.href=url;a.download=`${what==="record"?"dues-record":"dues"}_${new Date().toISOString().slice(0,10)}.csv`;
    document.body.appendChild(a);a.click();a.remove();
    setTimeout(()=>URL.revokeObjectURL(url),30000);
    // Telegram's own browser can ignore a download without an error.
    if(_inTelegramApp())toast(`No file? Open this page in your browser, or send /dues_${what} in the group.`,6000);
  }catch(e){toast(e.message,4000);}
};
let _importShown=null;   // the list as checked: {text, to, check}
const _importTo=()=>(document.getElementById("import-to")?.value||"").trim();
window.importDues=async function(){
  const to=_importTo(),text=(document.getElementById("import-text")?.value||"").trim(),el=document.getElementById("import-check");
  if(!text){toast("Add one person per line first.",2500);return;}
  try{
    const p=await _duesPost("/import",{text,pay_to:to,preview:true});
    _importShown={text,to,check:p.check};
    const fresh=p.entries.filter(e=>e.is_new_name);
    el.innerHTML=`<p class="dues-import-new">💳 ${esc(p.to_line)}</p><ul class="dues-import-list">${p.entries.map(e=>`<li>${esc(e.line)}${e.reason?` <span class="dues-settings-sub">(${esc(e.reason)})</span>`:""}</li>`).join("")}</ul>
      ${fresh.length?`<p class="dues-import-new">⚠️ Not known here, each becomes a new person: ${fresh.map(e=>esc(e.label)+(e.similar?` (did you mean ${esc(e.similar)}?)`:"")).join(", ")}</p>`:""}
      <p class="dues-settings-sub">Nothing is saved yet. The group sees the list. ${_FUND} doesn't change.</p>
      <button class="btn btn-primary dues-wide" id="import-add" data-on-click="addImported">Add ${p.count===1?"it":`these ${p.count}`}</button>`;
  }catch(e){if(el)el.innerHTML="";_importShown=null;toast(e.message,6000);}
};
window.addImported=async function(){
  const now=(document.getElementById("import-text")?.value||"").trim(),btn=document.getElementById("import-add");
  if(!_importShown||now!==_importShown.text||_importTo()!==_importShown.to){toast("The list changed. Check it again first.",3500);return window.importDues();}
  if(btn)btn.disabled=true;
  try{
    const r=await _duesPost("/import",{text:now,pay_to:_importShown.to,preview:false,check:_importShown.check});
    _importShown=null;
    document.getElementById("import-text").value=document.getElementById("import-to").value="";
    document.getElementById("import-check").innerHTML="";
    toast(`✅ ${r.count} added`,2800);
    await refreshDues();
  }catch(e){if(btn)btn.disabled=false;toast(e.message,6000);}
};
window.newSeason=async function(){
  let p;
  try{p=await _duesGet("/new-season");}catch(e){toast(e.message,6000);return;}
  if(!p.members&&!p.fund_balance){toast("Nothing to reset: all balances and the fund are at zero.",3500);return;}
  _showDuesModal("Start a new season?",
    `Clears ${p.members} balance${p.members===1?"":"s"}: ${_money(p.owed_total)} still owed is forgiven, ${_money(p.credit_total)} in credits is cleared. History is kept. This can't be undone.`,"",
    async()=>{
      await _duesPost("/new-season",{zero_fund:_duesModalChoice()==="zero"});
      toast("🏁 New season started",3000);
      await refreshDues();
    },{hideInput:true,confirmLabel:"Start new season",
       choice:{label:`${_FUND} (${_money(p.fund_balance)})`,options:[["carry","Keep it"],["zero","Empty it"]]}});
};
window.turnOffDues=async function(){
  if(!await _confirmAction("Turn off dues for this group?\n\nBalances and history are kept, but nothing can be paid or settled until it's on again. Games that end while it's off are never charged."))return;
  try{
    await _duesPostEmpty("/disable");
    groupData.dues_enabled=false;
    toast("⛔ Dues is off",3000);
    _syncViewTabs();
    await loadDuesSection();
  }catch(e){toast(e.message,4000);}
};

window.saveSettings=async function(){
  const vpa=(document.getElementById("settings-vpa")?.value||"").trim()||null;
  const code=document.getElementById("settings-currency")?.value||_cur.code;
  const body={};
  if(code!==_cur.code){
    // A new currency changes how the step is read: send it alone first;
    // the server resets the step to that currency's default.
    if(!await _confirmAction(`Switch this group's currency to ${code}? Only possible while no money is recorded.`))return;
    body.currency=code;
  }else{
    const step=_moneyIn(document.getElementById("settings-step")?.value||"");
    if(!isNaN(step)&&step>0)body.dues_round_step=step;
  }
  if(vpa)body.upi_vpa=vpa;
  // Without it, a settled game keeps the address it was settled with.
  if(vpa&&document.getElementById("settings-vpa-all")?.checked)body.upi_settled_too=true;
  body.treasury_upi=(document.getElementById("settings-treasury")?.value||"").trim();
  try{
    await _duesPatch("/settings",body);
    toast("✅ Settings saved",2500);
    _duesSettings=await _duesGet("/settings");
    renderSettingsAdmin();
    await refreshDues();
  }catch(e){toast(e.message||"Save failed.",4000);}
};

window.toggleDuesAdmin=function(){
  const body=document.getElementById("dues-admin-body");
  const btn=document.getElementById("dues-admin-toggle");
  if(!body||!btn)return;
  const hidden=body.classList.toggle("hidden");
  btn.textContent=hidden?"▼":"▲";
};

// ── Recurring template schedules (self-serve — no separate API token
// needed) ──────────────────────────────────────────────────────────────
const WEEKDAYS=["monday","tuesday","wednesday","thursday","friday","saturday","sunday"];
let _templatesScheduleOpen=false, _templatesCache=null, _templatesEditingName=null, _templatesCreatingNew=false;

// Called when the Templates panel is opened from the admin menu. The cache is
// reused (templates change rarely and edits update it in place); the polling
// refresh at the top of the file keys off _templatesScheduleOpen.
async function _ensureTemplatesLoaded(){
  _templatesScheduleOpen=true;
  if(!_templatesCache)await loadTemplatesSchedule();
  else renderTemplatesSchedule();
}

async function loadTemplatesSchedule(){
  const body=document.getElementById("templates-schedule-body");
  if(!body||!_idToken)return;
  body.innerHTML='<div class="sched-empty">Loading…</div>';
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/templates`,
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to load templates");
    _templatesCache=await res.json();
    // Also load the one-time pending list (if not already cached) so a
    // template that's only referenced by a pending one-off fire — never
    // schedule_enabled — doesn't get mislabeled "Not scheduled" below.
    if(!_scheduledOnceCache){
      try{
        const r2=await fetch(`/api/v1/web/group/${URL_TOKEN}/scheduled-rollcalls`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(5000)});
        if(r2.ok)_scheduledOnceCache=(await r2.json()).items||[];
      }catch(_){/* best-effort — Templates list still renders without it */}
    }
    renderTemplatesSchedule();
  }catch(e){
    body.innerHTML=`<div class="sched-empty">${esc(e.message||"Could not load templates")}</div>`;
  }
}

// Blank stub for the "+ New Template" form — same shape renderTemplateEditForm
// expects from a real template, just empty. Uses the "__new__" key instead
// of a real name so form element ids stay stable while the name itself is
// still being typed (a name isn't known — or valid as an id fragment —
// until the admin enters one).
function _blankNewTemplate(){
  return {name:"__new__", title:"", location:"", fee:"", limit:null,
    event_day:null, event_time:null, recurrence_type:"weekly",
    schedule_day:null, schedule_time:"09:00", schedule_enabled:false, schedule_expires_at:null};
}

window.toggleNewTemplateForm=function(){
  _templatesCreatingNew=!_templatesCreatingNew;
  if(_templatesCreatingNew)_templatesEditingName=null; // one form open at a time
  renderTemplatesSchedule();
};

function renderTemplatesSchedule(){
  const body=document.getElementById("templates-schedule-body");
  if(!body)return;
  const newBtnRow=`<div style="margin-bottom:10px">
    <button class="id-change" style="width:100%;padding:8px;text-align:center;border:1.5px dashed var(--border);border-radius:8px" data-on-click="toggleNewTemplateForm">${_templatesCreatingNew?"✕ Cancel":"➕ New Template"}</button>
    ${_templatesCreatingNew?renderTemplateEditForm(_blankNewTemplate(),true):""}
  </div>`;
  if(!_templatesCache||!_templatesCache.length){
    body.innerHTML=newBtnRow+'<div class="sched-empty">No templates yet — tap "New Template" above, or create one with /set_template in the group.</div>';
    return;
  }
  body.innerHTML=newBtnRow+_templatesCache.map(t=>{
    const enabled=t.schedule_enabled;
    const recLabel={daily:"daily",weekly:"weekly",biweekly:"every 2 weeks",monthly:"monthly"}[t.recurrence_type]||t.recurrence_type;
    // A template with no recurring schedule can still have a pending
    // one-time fire referencing it (the New Rollcall modal's Schedule ->
    // Once path saves a template but never sets schedule_enabled) — cross-
    // reference so it doesn't get mislabeled "Not scheduled" when it
    // genuinely has something coming up.
    const pendingOnce=!enabled&&(_scheduledOnceCache||[]).find(p=>p.title===t.name);
    const nextEpoch=enabled?(t.next_open_at?new Date(t.next_open_at).getTime()/1000:null):(pendingOnce?new Date(pendingOnce.scheduled_at).getTime()/1000:null);
    const cd=nextEpoch?formatCountdown(nextEpoch):null;
    const cdHtml=cd?` <span class="cd-pill${cd.includes("m")&&!cd.includes("h")?" soon":""}">${esc(cd)}</span>`:"";
    const when=(enabled
      ?`Opens ${t.recurrence_type==="monthly"
        ?`day ${esc(t.schedule_day)} of each month at ${esc(t.schedule_time)}`
        :t.recurrence_type==="daily"
          ?`every day at ${esc(t.schedule_time)}`
          :`${esc((t.schedule_day||"").replace(/^./,c=>c.toUpperCase()))} ${esc(t.schedule_time)} (${recLabel})`}`
      :pendingOnce
        ?`One-time: ${esc(new Date(pendingOnce.scheduled_at).toLocaleString(undefined,{month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"}))}`
        :"Not scheduled")+cdHtml;
    const closes=(t.event_day&&t.event_time)
      ?`Closes ${esc((t.event_day||"").replace(/^./,c=>c.toUpperCase()))} ${esc(t.event_time)}`
      :"";
    const expires=(enabled&&t.schedule_expires_at)?`Until ${esc(t.schedule_expires_at)}`:"";
    const meta=[t.location,t.fee?_feeText(t.fee):null,t.limit?`Cap ${t.limit}`:null].filter(Boolean).join(" · ");
    const editing=_templatesEditingName===t.name;
    return `<div class="sched-item" style="flex-direction:column;align-items:stretch">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;width:100%">
        <div class="sched-item-info">
          <div class="sched-item-title">${esc(t.title||t.name)}</div>
          <div class="sched-item-time">${when}${closes?" · "+closes:""}${expires?" · "+expires:""}</div>
          ${meta?`<div class="upcoming-meta">${esc(meta)}</div>`:""}
        </div>
        <div style="display:flex;align-items:center;gap:6px;flex-shrink:0">
          <button class="id-change" title="Start a rollcall from this template now" data-on-click="startTemplateNow" data-args="${rcArgs(t.name)}">▶️</button>
          <label class="admin-toggle" title="${enabled?'Disable':'Enable'} schedule">
            <input type="checkbox" ${enabled?"checked":""} data-on-change="toggleTemplateSchedule" data-args="${rcArgs(t.name,RC_CHECKED)}"/>
            <span class="admin-toggle-slider"></span>
          </label>
          <button class="id-change" data-on-click="toggleTemplateEditForm" data-args="${rcArgs(t.name)}">${editing?"✕":"✏️"}</button>
          <button class="id-change" title="Delete this template" data-on-click="deleteTemplate" data-args="${rcArgs(t.name)}">🗑</button>
        </div>
      </div>
      ${editing?renderTemplateEditForm(t):""}
    </div>`;
  }).join("");
}

function renderTemplateEditForm(t,isNew){
  const isMonthly=t.recurrence_type==="monthly";
  const isDaily=t.recurrence_type==="daily";
  const safeName=esc(t.name);
  // For a monthly template, schedule_day holds a day-of-month number (e.g.
  // "15"), not a weekday name — it never matches an option below. Without
  // a placeholder, the browser silently pre-selects "Monday" (the first
  // option) with nothing actually chosen; an admin switching recurrence
  // from monthly to weekly could then save that unintended default. A
  // disabled placeholder forces an explicit pick, or an empty value that
  // the backend correctly rejects instead of silently saving "Monday".
  const scheduleDayIsWeekday=WEEKDAYS.includes(t.schedule_day);
  const dayOpts=(scheduleDayIsWeekday?"":'<option value="" disabled selected>Choose a day…</option>')
    +WEEKDAYS.map(d=>`<option value="${d}" ${t.schedule_day===d?"selected":""}>${d[0].toUpperCase()+d.slice(1)}</option>`).join("");
  const eventDayOpts='<option value="">No fixed day</option>'+WEEKDAYS.map(d=>`<option value="${d}" ${t.event_day===d?"selected":""}>${d[0].toUpperCase()+d.slice(1)}</option>`).join("");
  const inp=(id,val,ph)=>`<input id="${id}" type="text" placeholder="${ph}" value="${esc(val||"")}" style="flex:1;padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem"/>`;
  const sublabel=text=>`<div style="font-size:.72rem;color:var(--sub);margin-top:-4px">${text}</div>`;
  // A new template is created content-only, same as one made with the
  // Telegram /set_template command — scheduling is already a separate,
  // later step for existing templates too (the row's own enable toggle),
  // so skipping the schedule section here avoids ambiguity about whether
  // default values sitting in an unfilled section should actually save.
  return `<div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--border);display:flex;flex-direction:column;gap:8px">
    ${isNew?`<div class="id-prompt-label" style="text-align:left;margin-bottom:0">Name</div>
    ${sublabel("Internal identifier only — not shown to voters. Use the Title below for that.")}
    <input id="tsf-name-__new__" type="text" placeholder="e.g. sunday-badminton" maxlength="50" style="padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem"/>`:""}
    <div class="id-prompt-label" style="text-align:left;margin-bottom:0">Details</div>
    ${inp(`tsf-title-${safeName}`,t.title,"Title")}
    <div style="display:flex;gap:8px">
      ${inp(`tsf-location-${safeName}`,t.location,"Location")}
      ${inp(`tsf-fee-${safeName}`,t.fee,"Fee")}
    </div>
    <input id="tsf-limit-${safeName}" type="number" min="1" max="1000" placeholder="Cap (max attendees)" value="${t.limit||""}" style="padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem"/>

    <div class="id-prompt-label" style="text-align:left;margin-bottom:0;margin-top:4px">🏟 Event day &amp; time</div>
    ${sublabel("When the game itself happens — closes voting on any rollcall started from this template.")}
    <div style="display:flex;gap:8px">
      <select id="tsf-eventday-${safeName}" style="flex:1;padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem">${eventDayOpts}</select>
      <input id="tsf-eventtime-${safeName}" type="time" value="${esc(t.event_time||"")}" style="flex:1;padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem"/>
    </div>

    ${isNew?`${sublabel("You can set a recurring auto-start schedule after creating, from this list.")}`:`
    <div class="id-prompt-label" style="text-align:left;margin-bottom:0;margin-top:4px">🗓 Auto-start schedule</div>
    ${sublabel("When this template repeats and opens a new rollcall automatically — separate from the event time above.")}
    <label style="font-size:.78rem;font-weight:600;color:var(--sub)">Repeat</label>
    <div style="display:flex;gap:8px">
      <select id="tsf-rec-${safeName}" data-on-change="_onTsfRecurrenceChange" data-args="${rcArgs(t.name)}" style="flex:1;padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem">
        <option value="daily" ${isDaily?"selected":""}>Daily</option>
        <option value="weekly" ${t.recurrence_type==="weekly"?"selected":""}>Weekly</option>
        <option value="biweekly" ${t.recurrence_type==="biweekly"?"selected":""}>Every 2 weeks</option>
        <option value="monthly" ${isMonthly?"selected":""}>Monthly</option>
      </select>
    </div>
    <div style="display:flex;gap:8px">
      <select id="tsf-day-${safeName}" style="flex:1;padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem;${isMonthly||isDaily?"display:none":""}">${dayOpts}</select>
      <input id="tsf-monthday-${safeName}" type="number" min="1" max="31" placeholder="Day (1-31)" value="${isMonthly?esc(t.schedule_day||""):""}" style="flex:1;padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem;${isMonthly?"":"display:none"}"/>
      <input id="tsf-time-${safeName}" type="time" value="${esc(t.schedule_time||"09:00")}" style="flex:1;padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem"/>
    </div>
    <div class="id-prompt-label" style="text-align:left;margin-bottom:0;margin-top:4px">Auto-disable after</div>
    <div style="display:flex;gap:8px">
      <select id="tsf-expmode-${safeName}" data-on-change="uiShowSiblingDate" data-args="${rcArgs(RC_THIS)}" style="flex:1;padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem">
        <option value="12m">12 months from now</option>
        <option value="6m">6 months from now</option>
        <option value="custom" selected>Custom date</option>
      </select>
      <input id="tsf-expdate-${safeName}" type="date" value="${esc(t.schedule_expires_at||"")}" style="flex:1;padding:8px 10px;border-radius:8px;border:1.5px solid var(--border);background:var(--card);color:var(--text);font-size:.85rem"/>
    </div>
    ${sublabel("The template stays — only the recurring schedule turns off, and you can re-enable it anytime.")}`}
    <button class="btn btn-primary" style="padding:9px" data-on-click="saveTemplate" data-args="${rcArgs(t.name)}">${isNew?"➕ Create":"💾 Save"}</button>
  </div>`;
}

window.startTemplateNow=async function(name){
  if(!await _confirmAction(`Start a rollcall from "${name}" now?`))return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/templates/${encodeURIComponent(name)}/start`,{
      method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id_token:_idToken}),
      signal:AbortSignal.timeout(10000),
    });
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to start rollcall");
    toast(`✅ Started from ${name}`,2500);
    activeTabIdx=0;
    await loadGroup();
  }catch(e){toast(e.message||"Could not start rollcall",4000);}
};

window.deleteTemplate=async function(name){
  if(!await _confirmAction(`Delete template "${name}"? This cannot be undone — any recurring schedule on it will stop too.`))return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/templates/${encodeURIComponent(name)}`,{
      method:"DELETE",headers:{"Content-Type":"application/json"},body:JSON.stringify({id_token:_idToken}),
      signal:AbortSignal.timeout(10000),
    });
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to delete template");
    toast(`🗑 Deleted "${name}"`,2500);
    _templatesEditingName=_templatesEditingName===name?null:_templatesEditingName;
    _templatesCache=null;
    await loadTemplatesSchedule();
  }catch(e){toast(e.message||"Could not delete template",4000);}
};

window._onTsfRecurrenceChange=function(name){
  const rec=document.getElementById(`tsf-rec-${name}`).value;
  const isMonthly=rec==="monthly";
  const isDaily=rec==="daily";
  document.getElementById(`tsf-day-${name}`).style.display=(isMonthly||isDaily)?"none":"";
  document.getElementById(`tsf-monthday-${name}`).style.display=isMonthly?"":"none";
};

window.toggleTemplateEditForm=function(name){
  _templatesEditingName=_templatesEditingName===name?null:name;
  if(_templatesEditingName)_templatesCreatingNew=false; // one form open at a time
  renderTemplatesSchedule();
};

window.saveTemplate=async function(key){
  // key is either an existing template's real name, or the "__new__"
  // sentinel renderTemplateEditForm uses for the create form — resolve the
  // actual name to save under, but keep using `key` to read form element
  // ids (that's what they were rendered with).
  const isNew=key==="__new__";
  let name=key;
  if(isNew){
    name=(document.getElementById("tsf-name-__new__")?.value||"").trim();
    if(!name){toast("Enter a name for the template.",2500);return;}
    if((_templatesCache||[]).some(t=>t.name.toLowerCase()===name.toLowerCase())){
      toast(`A template named "${name}" already exists.`,3000);
      return;
    }
  }
  // Only push a schedule update if the schedule is already enabled for this
  // template — otherwise saving content-only edits would silently switch a
  // disabled schedule on using whatever defaults happen to sit in the form.
  // Always false for a new template — its create form has no schedule
  // section (see renderTemplateEditForm), scheduling is a separate step.
  const current=(_templatesCache||[]).find(t=>t.name===key);
  const scheduleWasEnabled=!isNew&&!!(current&&current.schedule_enabled);

  let scheduleBody=null;
  if(scheduleWasEnabled){
    const recurrence_type=document.getElementById(`tsf-rec-${key}`).value;
    const schedule_time=document.getElementById(`tsf-time-${key}`).value;
    if(!schedule_time){toast("Pick a time first.",2500);return;}
    scheduleBody={id_token:_idToken,recurrence_type,schedule_time};
    if(recurrence_type==="monthly"){
      const md=parseInt(document.getElementById(`tsf-monthday-${key}`).value,10);
      if(!md||md<1||md>31){toast("Enter a day of month (1-31).",2500);return;}
      scheduleBody.monthly_day=md;
    }else if(recurrence_type!=="daily"){
      scheduleBody.schedule_day=document.getElementById(`tsf-day-${key}`).value;
    }
    const expMode=document.getElementById(`tsf-expmode-${key}`)?.value;
    if(expMode==="custom"){
      const expDate=document.getElementById(`tsf-expdate-${key}`)?.value;
      if(!expDate){toast("Pick an auto-disable date, or choose 6/12 months.",2500);return;}
      scheduleBody.expires_at=expDate;
    }else if(expMode){
      const months=expMode==="6m"?6:12;
      const d=new Date();
      d.setMonth(d.getMonth()+months);
      const pad=n=>String(n).padStart(2,"0");
      scheduleBody.expires_at=`${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}`;
    }
  }
  const contentBody={
    id_token:_idToken,
    title:document.getElementById(`tsf-title-${key}`).value||null,
    location:document.getElementById(`tsf-location-${key}`).value||null,
    fee:document.getElementById(`tsf-fee-${key}`).value||null,
  };
  // 0 is the backend's "explicitly clear the cap" sentinel (no real limit
  // is ever 0) — sent when the field is left blank, so clearing it here
  // actually removes the cap instead of silently preserving the old one.
  const limitVal=document.getElementById(`tsf-limit-${key}`).value;
  contentBody.limit=limitVal?parseInt(limitVal,10):0;

  // Event day/time (when the game happens — auto-closes the rollcall) is
  // separate from the schedule above (when the template auto-opens). Both
  // or neither — a lone value silently does nothing on the backend.
  const eventDay=document.getElementById(`tsf-eventday-${key}`).value||null;
  const eventTime=document.getElementById(`tsf-eventtime-${key}`).value||null;
  if((eventDay&&!eventTime)||(!eventDay&&eventTime)){
    toast("Set both event day and time, or leave both blank.",3000);
    return;
  }
  contentBody.event_day=eventDay;
  contentBody.event_time=eventTime;

  try{
    // Content first, then schedule (only when already enabled) — either can
    // fail independently; both errors surface clearly rather than silently
    // only saving one half.
    const contentRes=await fetch(`/api/v1/web/group/${URL_TOKEN}/templates/${encodeURIComponent(name)}`,{
      method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify(contentBody),
      signal:AbortSignal.timeout(8000),
    });
    if(!contentRes.ok)throw new Error((await contentRes.json().catch(()=>({}))).detail||"Failed to save template details");
    let updated=await contentRes.json();

    if(scheduleBody){
      const schedRes=await fetch(`/api/v1/web/group/${URL_TOKEN}/templates/${encodeURIComponent(name)}/schedule`,{
        method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify(scheduleBody),
        signal:AbortSignal.timeout(8000),
      });
      if(!schedRes.ok)throw new Error((await schedRes.json().catch(()=>({}))).detail||"Details saved, but schedule failed to save");
      updated=await schedRes.json();
    }

    if(isNew){
      _templatesCache=[...(_templatesCache||[]),updated];
      _templatesCreatingNew=false;
      toast(`➕ Created ${name}`,2500);
    }else{
      _templatesCache=_templatesCache.map(t=>t.name===name?updated:t);
      _templatesEditingName=null;
      toast(`💾 Saved ${name}`,2500);
    }
    renderTemplatesSchedule();
  }catch(e){toast(e.message||"Could not save template",4000);}
};

window.toggleTemplateSchedule=async function(name,enabled){
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/templates/${encodeURIComponent(name)}/schedule/${enabled?"enable":"disable"}`,{
      method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id_token:_idToken}),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to update schedule");
    const updated=await res.json();
    _templatesCache=_templatesCache.map(t=>t.name===name?updated:t);
    renderTemplatesSchedule();
    toast(enabled?`🟢 ${name} enabled`:`🔴 ${name} disabled`,2000);
  }catch(e){
    toast(e.message||"Could not update schedule",4000);
    renderTemplatesSchedule(); // revert the toggle's optimistic UI state
  }
};

// paid: only a payment was recorded. The games to settle stay as they are, and
// an admin marking a whole team paid must stay under the request limit.
// mine: it was the admin's own payment, or money they collected.
async function refreshDues({paid=false,mine=true}={}){
  if(!_idToken)return;
  try{
    if(!paid||mine){
      _duesMemberData=await _duesGet("/my");
      renderMemberDues();
    }
    if(_isWebAdmin){
      _duesSummaryData=await _duesGet("/summary");
      renderBalancesTable();
      renderFundAdmin();
      if(paid){renderTodo();_showFund();}
      else await loadSettle();                // draws To do too
    }
  }catch(e){console.warn("refreshDues:",e.message);}
}

// ── Merge Identities (fold a fragmented proxy name into a real member or
// another proxy so stats/dues/ghost-tracking count them once) ──────────────
let _identityMergeOpen=false, _identitiesCache=null, _identityGroupsCache=null,
    _suggestionsCache=null, _discardedCache=null, _identityDiscardedOpen=false,
    _standaloneCache=null, _identityStandaloneOpen=false,
    _identityUnmatchedOpen=true, _identityNoMatchOpen=false, _imTargetCombo=null,
    _mergePendingCount=0;   // names with a likely match — the admin-menu badge

window._toggleExtraAliases=function(btn){
  const extra=btn.previousElementSibling;
  if(!extra)return;
  const hidden=extra.classList.contains("hidden");
  // Counts .alias-pill descendants when present (alias lists); falls back
  // to direct children for other "+N more" uses (e.g. the merge review
  // list's rows, which aren't alias pills).
  const n=extra.querySelectorAll(".alias-pill").length||extra.children.length;
  if(hidden){extra.classList.remove("hidden");btn.textContent="show less";}
  else{extra.classList.add("hidden");btn.textContent=`+${n} more`;}
};

window.toggleIdentityNoMatch=function(){
  _identityNoMatchOpen=!_identityNoMatchOpen;
  const body=document.getElementById("im-nomatch-body");
  const ch=document.getElementById("im-nomatch-chevron");
  if(body)body.classList.toggle("hidden",!_identityNoMatchOpen);
  if(ch)ch.textContent=_identityNoMatchOpen?"▲":"▼";
};

window.toggleIdentityUnmatched=function(){
  _identityUnmatchedOpen=!_identityUnmatchedOpen;
  const body=document.getElementById("im-unmatched-body");
  const ch=document.getElementById("im-unmatched-chevron");
  if(body)body.classList.toggle("hidden",!_identityUnmatchedOpen);
  if(ch)ch.textContent=_identityUnmatchedOpen?"▲":"▼";
};

// Called when the Merge identities panel is opened from the admin menu.
// ── Rename people (services/rename.py; /rename in Telegram) ────────────────
let _renameList=[], _renameOpen=null, _split=null;
async function loadRenamePeople(){
  const body=$("rename-body");
  if(!body||!_idToken)return;
  if(!_renameList.length)body.innerHTML='<div class="sched-empty">Loading…</div>';
  try{
    const res=await fetch(`${API_GROUP}/identities`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    const d=await res.json().catch(()=>({}));
    if(!res.ok)throw new Error(d.detail||"Couldn't load names");
    // A name merged into someone is that person: rename them instead.
    _renameList=(d.identities||[]).filter(i=>i.kind==="user"||!i.merged_into);
    renderRenameList();
  }catch(e){body.innerHTML=`<div class="sched-empty">${esc(e.message||"Couldn't load names")}</div>`;}
}
const _renameKey=i=>i.kind==="user"?"u"+i.user_id:"p"+i.proxy_name;
window.renderRenameList=function(){
  const body=$("rename-body");
  if(!body)return;
  const q=($("rename-search").value||"").trim().toLowerCase();
  const rows=_renameList.filter(i=>!q||(i.display_name+" "+(i.account_name||"")).toLowerCase().includes(q));
  body.innerHTML=rows.map(i=>{
    const key=_renameKey(i);
    const tag=i.kind==="proxy"?"guest":i.account_name?`really ${i.account_name}`:"";
    if(_split&&key==="p"+_split.guest)return _splitHtml();
    if(key===_renameOpen)return `<div class="gr-row rename-row" style="cursor:default">
      <input id="rename-input" class="add-guest-input" type="text" maxlength="40" value="${esc(i.display_name)}" aria-label="New name for ${esc(i.display_name)}" autocomplete="off" data-on-keydown="renameKeydown" data-args='[{"$":"event"}]'/>
      <div class="rename-btns"><button class="btn btn-secondary" data-on-click="saveRename">Save</button>
      ${i.account_name?`<button class="btn btn-secondary" data-on-click="saveRename" data-args="[true]">Use their own name</button>`:""}
      ${i.kind==="proxy"?`<button class="btn btn-secondary" data-on-click="openSplit" data-args="${rcArgs(i.proxy_name)}">Two people?</button>`:""}
      <button class="btn btn-secondary" data-on-click="openRename" data-args="[null]">Cancel</button></div></div>`;
    return `<div class="gr-row" style="cursor:default"><span class="gr-name">${esc(i.display_name)}${tag?` <span class="gr-tag">${esc(tag)}</span>`:""}</span>
      <button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem" aria-label="Rename ${esc(i.display_name)}" data-on-click="openRename" data-args="${rcArgs(key)}">Rename</button></div>`;
  }).join("")||'<div class="sched-empty">No one by that name.</div>';
};
// One guest name that was two people (services/rename.split).
function _splitHtml(){
  const s=_split;
  return `<div class="gr-row rename-row" id="split-box" style="cursor:default">
    <div style="flex:1 0 100%"><b>${esc(s.guest)}</b> — tick the games that were someone else's.</div>
    <div style="flex:1 0 100%;max-height:280px;overflow:auto">${s.games.map(g=>`<label class="gr-row"><input type="checkbox" value="${g.rollcall_id}" ${s.on.has(g.rollcall_id)?"checked":""} data-on-change="splitTick" data-args="[${g.rollcall_id}]"/><span class="gr-name">${esc(g.title)} <span class="gr-tag">${esc(g.day)}${g.open?" · open":""}</span></span></label>`).join("")}</div>
    <input id="split-name" class="add-guest-input" type="text" maxlength="40" value="${esc(s.name)}" placeholder="Whose games are they?" aria-label="Name of the other person" autocomplete="off" data-on-input="splitName"/>
    <div class="rename-btns"><button class="btn btn-secondary" data-on-click="saveSplit">Move ${s.on.size} game${s.on.size===1?"":"s"}</button>
    <button class="btn btn-secondary" data-on-click="splitAll">${s.on.size===s.games.length?"Untick all":"Tick all"}</button>
    <button class="btn btn-secondary" data-on-click="closeSplit">Cancel</button></div></div>`;
}
window.openSplit=async function(guest){
  try{
    const res=await fetch(`${API_GROUP}/identities/games?guest=${encodeURIComponent(guest)}`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    const d=await res.json().catch(()=>({}));
    if(!res.ok)throw new Error(d.detail||"Couldn't load their games");
    if(!d.games.length){toast("No games on record for them",3000);return;}
    _split={guest,games:d.games,on:new Set(),name:""};
    renderRenameList();
  }catch(e){toast(e.message||"Couldn't load their games",4500);}
};
window.splitName=function(){if(_split)_split.name=$("split-name").value;};
window.splitTick=function(id){
  if(!_split)return;
  _split.on.has(id)?_split.on.delete(id):_split.on.add(id);
  const b=$("split-box").querySelectorAll(".rename-btns button"), n=_split.on.size;
  b[0].textContent=`Move ${n} game${n===1?"":"s"}`;
  b[1].textContent=n===_split.games.length?"Untick all":"Tick all";
};
window.splitAll=function(){
  _split.on=new Set(_split.on.size===_split.games.length?[]:_split.games.map(g=>g.rollcall_id));
  renderRenameList();
};
window.closeSplit=function(){_split=null;_renameOpen=null;renderRenameList();};
window.saveSplit=async function(){
  const s=_split;
  if(!s||_renameBusy)return;
  if(!s.on.size){toast("Tick the games that were someone else's",3000);return;}
  if(!s.name.trim()){toast("Type whose games they are",3000);$("split-name").focus();return;}
  _renameBusy=true;
  try{
    const res=await fetch(`${API_GROUP}/identities/split`,{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,guest:s.guest,other:s.name.trim(),rollcall_ids:[...s.on]}),
      signal:AbortSignal.timeout(20000)});
    const d=await res.json().catch(()=>({}));
    if(!res.ok)throw new Error(d.detail||"Couldn't separate them");
    toast(`✂️ ${d.moved} game${d.moved===1?"":"s"} moved to ${d.other}`,3500);
    _split=null;_renameOpen=null;_identitiesCache=null;
    await loadRenamePeople();
    loadGroup().catch(()=>{});
  }catch(e){toast(e.message||"Couldn't separate them",5000);}
  finally{_renameBusy=false;}
};
window.openRename=function(key){
  _split=null;_renameOpen=key;renderRenameList();
  const inp=$("rename-input");
  if(inp){inp.focus();inp.select();}
};
window.renameKeydown=function(e){
  if(e.key==="Enter"&&!e.isComposing){e.preventDefault();saveRename();}
  else if(e.key==="Escape")openRename(null);
};
let _renameBusy=false;
window.saveRename=async function(own){
  const i=_renameList.find(x=>_renameKey(x)===_renameOpen);
  if(!i||_renameBusy)return;
  const name=$("rename-input").value.trim();
  if(!own&&!name){toast("Type the new name",2500);return;}
  _renameBusy=true;
  try{
    const res=await fetch(`${API_GROUP}/identities/rename`,{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,user_id:i.user_id,guest:i.kind==="proxy"?i.proxy_name:null,new_name:own===true?null:name}),
      signal:AbortSignal.timeout(10000)});
    const d=await res.json().catch(()=>({}));
    if(!res.ok)throw new Error(d.detail||"Couldn't rename them");
    toast(d.only_game?`✏️ ${d.old} on ${d.only_game} is now ${d.new} (that game only)`:d.changed?`✏️ ${d.old} is now ${d.new}`+(d.past_games?` — ${d.past_games} earlier game${d.past_games===1?"":"s"} came along. Two different people? Rename → Two people?`:""):`Already called ${d.new}`,d.past_games?6500:3000);
    _renameOpen=null;_identitiesCache=null;
    await loadRenamePeople();
    loadGroup().catch(()=>{});
  }catch(e){toast(e.message||"Couldn't rename them",4500);}
  finally{_renameBusy=false;}
};

async function _ensureIdentityMergeLoaded(){
  _identityMergeOpen=true;
  if(!_identitiesCache)await loadIdentityMerge();
  else renderIdentityMerge();
}

async function loadIdentityMerge(){
  const body=document.getElementById("identity-merge-body");
  if(!body||!_idToken)return;
  body.innerHTML='<div class="sched-empty">Loading…</div>';
  try{
    const[idRes,sugRes]=await Promise.all([
      fetch(`/api/v1/web/group/${URL_TOKEN}/identities`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)}),
      fetch(`/api/v1/web/group/${URL_TOKEN}/identities/suggestions`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)}),
    ]);
    if(!idRes.ok)throw new Error((await idRes.json().catch(()=>({}))).detail||"Failed to load identities");
    const idData=await idRes.json();
    _identitiesCache=idData.identities||[];
    _identityGroupsCache=idData.groups||[];
    _discardedCache=idData.discarded||[];
    _standaloneCache=idData.standalone||[];
    const sugData=sugRes.ok?await sugRes.json():{};
    _suggestionsCache=sugData.suggestions||[];
    _mergePendingCount=sugData.pending_count||0;
    _syncMergeBadge();
    renderIdentityMerge();
  }catch(e){
    body.innerHTML=`<div class="sched-empty">${esc(e.message||"Could not load identities")}</div>`;
  }
}

function _identityKey(kind,userId,proxyName){
  // Preserves the proxy name's original casing — this becomes the
  // manual-merge target select's option value, submitted verbatim as
  // canonical_proxy_name. Matching on the backend is case-insensitive
  // (see services/identity.py), but the FIRST time a name becomes a
  // canonical, whatever casing is sent here is what gets stored.
  return kind==="user"?`u:${userId}`:`p:${proxyName||""}`;
}

// Case-insensitive variant used only for matching an identity to its group
// of aliases — casing between get_all_proxy_names and a link's stored
// canonical_proxy_name isn't guaranteed identical, so exact-match would
// silently drop the alias list for some canonicals.
function _identityMapKey(kind,userId,proxyName){
  return kind==="user"?`u:${userId}`:`p:${(proxyName||"").toLowerCase()}`;
}

function _buildTargetOptions(excludeProxyNameLower){
  // TO list: real users first (kept prominent, per feedback that actual
  // members should anchor the target side), then canonical-eligible
  // proxies only — an already-merged proxy (merged_into set) is just an
  // alias of some other identity, so listing it here too would show the
  // same person twice (once as itself, once as whatever it resolves to).
  // Also excludes whichever proxy is currently picked as FROM, so the
  // same identity can never be selected on both sides (that's the only
  // way a manual pick could look like a self-merge/cycle; the backend
  // also rejects it, this just stops the UI from offering it).
  // Standalone names ARE offered here (that's the entire point of the
  // status) — labelled "(guest)" so it's clear they're a confirmed person
  // rather than an unreviewed name.
  const identities=_identitiesCache||[];
  const users=identities.filter(i=>i.kind==="user");
  const proxies=identities.filter(i=>i.kind==="proxy"&&!i.merged_into&&i.proxy_name.toLowerCase()!==excludeProxyNameLower);
  const opt=i=>({value:_identityKey(i.kind,i.user_id,i.proxy_name),
                 label:i.display_name+(i.kind==="proxy"?(i.standalone?" (guest)":" (proxy)"):"")});
  return users.map(opt).concat(proxies.map(opt));
}

window._onImAliasChange=function(aliasValue){
  if(!_imTargetCombo)return;
  const opts=_buildTargetOptions((aliasValue||"").toLowerCase());
  _imTargetCombo.setOptions(opts);
  _imTargetCombo.setSelected(opts[0]||null);
};

// ── Suggestion lookup + unified review-row priority (items 1-3: fold the
// old separate "Suggested merges" section into the unmatched-names list,
// flag exact matches, sort by confidence then recency/frequency) ──────────
function _buildSuggestionIndex(suggestions){
  // Maps lowercased proxy name -> {s: suggestion, otherLabel}. Every
  // suggestion is indexed under its alias_proxy_name; proxy<->proxy
  // suggestions are ALSO indexed under candidate_proxy_name, because
  // list_suggestions only ever emits the alphabetically-first name as the
  // alias side (services/identity.py) — without this second entry, the
  // alphabetically-LATER name's own row would show no hint despite being
  // an equally valid match. The merge action is always the same call
  // regardless of which row triggered it (same alias/candidate pair) —
  // only the display label of "the other side" differs per row.
  const idx={};
  suggestions.forEach(s=>{
    const aliasKey=s.alias_proxy_name.toLowerCase();
    if(!(aliasKey in idx))idx[aliasKey]={s,otherLabel:s.candidate_display_name};
    if(s.candidate_kind==="proxy"){
      const candKey=s.candidate_proxy_name.toLowerCase();
      if(!(candKey in idx))idx[candKey]={s,otherLabel:s.alias_proxy_name};
    }
  });
  return idx;
}

const _CONF_TIER={exact_username:0,exact_first_name:1,exact_proxy:2,close:3};

function _buildUnifiedReviewRows(unmatched,suggestions){
  const sugIdx=_buildSuggestionIndex(suggestions);
  const rows=unmatched.map(row=>{
    const hit=sugIdx[row.proxy_name.toLowerCase()];
    return{
      row,
      suggestion:hit?hit.s:null,
      otherLabel:hit?hit.otherLabel:null,
      tier:hit?_CONF_TIER[hit.s.confidence]:4,
      score:hit?hit.s.score:99,
      count:row.proxy_count||0,
      lastSeen:row.proxy_last_seen||"",
    };
  });
  // Confidence tier first (exact username > exact name > exact proxy >
  // close > no suggestion), then closer fuzzy score first within a tier,
  // then — per admin preference — most-recently-used first, session count
  // as the tie-break (a name used last week outranks one used 20x a year
  // ago). last_seen is a sqlite "YYYY-MM-DD HH:MM:SS" string, lexically
  // sortable; "" (never seen) always sorts last.
  rows.sort((a,b)=>
    a.tier-b.tier ||
    a.score-b.score ||
    (b.lastSeen>a.lastSeen?1:b.lastSeen<a.lastSeen?-1:0) ||
    b.count-a.count
  );
  return rows;
}

// ── Lightweight searchable combobox (no external deps — this app has no
// build step). Keeps a hidden <input> holding the selected value so
// existing callers (doMergeIdentityManual) read .value exactly as when
// these were native <select> elements. ─────────────────────────────────
// Single delegated listener (registered once, not per mount) closes any
// open combobox dropdown on an outside click — mounting fresh listeners
// on `document` itself on every re-render would leak one per render.
document.addEventListener("click",e=>{
  document.querySelectorAll(".im-combo").forEach(wrap=>{
    if(!wrap.contains(e.target)){
      const list=wrap.querySelector(".im-combo-list");
      if(list)list.classList.add("hidden");
    }
  });
});

function _mountCombo({searchId,hiddenId,listId,options,onSelect}){
  const input=document.getElementById(searchId), hidden=document.getElementById(hiddenId),
        list=document.getElementById(listId);
  if(!input||!hidden||!list)return null;
  let filtered=options, activeIdx=-1;
  const render=()=>{
    list.innerHTML=filtered.length
      ?filtered.map((o,i)=>`<div class="im-combo-opt${i===activeIdx?" active":""}" data-i="${i}">${esc(o.label)}</div>`).join("")
      :`<div class="im-combo-empty">No matches</div>`;
  };
  const close=()=>{list.classList.add("hidden");activeIdx=-1;};
  const pick=o=>{hidden.value=o.value;input.value=o.label;close();if(onSelect)onSelect(o.value);};
  input.addEventListener("input",()=>{
    const q=input.value.trim().toLowerCase();
    filtered=options.filter(o=>o.label.toLowerCase().includes(q));
    activeIdx=-1;render();list.classList.remove("hidden");
  });
  input.addEventListener("focus",()=>{filtered=options;activeIdx=-1;render();list.classList.remove("hidden");});
  input.addEventListener("keydown",e=>{
    if(e.key==="ArrowDown"){e.preventDefault();activeIdx=Math.min(activeIdx+1,filtered.length-1);render();}
    else if(e.key==="ArrowUp"){e.preventDefault();activeIdx=Math.max(activeIdx-1,0);render();}
    else if(e.key==="Enter"){e.preventDefault();if(filtered[activeIdx])pick(filtered[activeIdx]);}
    else if(e.key==="Escape"){close();}
  });
  list.addEventListener("mousedown",e=>{
    const opt=e.target.closest(".im-combo-opt");if(!opt)return;
    e.preventDefault();pick(filtered[+opt.dataset.i]);
  });
  return{
    setOptions(o){options=o;filtered=o;},
    setSelected(o){hidden.value=o?o.value:"";input.value=o?o.label:"";},
  };
}

function renderIdentityMerge(){
  const body=document.getElementById("identity-merge-body");
  if(!body)return;
  const identities=_identitiesCache||[];
  const groups=_identityGroupsCache||[];
  const suggestions=_suggestionsCache||[];
  const discarded=_discardedCache||[];
  const standalone=_standaloneCache||[];

  let html="";

  // Precompute once so the review section (needs `unmatched`) can render
  // ahead of the already-merged Identities table.
  const groupsByKey={};
  groups.forEach(g=>{groupsByKey[_identityMapKey(g.kind,g.user_id,g.proxy_name)]=g.aliases;});
  const canonicalRows=identities.filter(i=>i.kind==="user"||!i.merged_into);
  const pill=a=>`<span class="alias-pill">${esc(a)}<span class="alias-pill-x" title="Unmerge" data-on-click="doUnmergeIdentity" data-args="${rcArgs(a)}">✕</span></span>`;
  const mergedRows=canonicalRows
    .map(row=>({row,aliases:groupsByKey[_identityMapKey(row.kind,row.user_id,row.proxy_name)]||[]}))
    .filter(x=>x.aliases.length>0);
  // Never merged into anything — nothing "resolved" here, but still worth
  // surfacing so obvious garbage (e.g. "2", "]") can be discarded even
  // when no fuzzy suggestion ever caught it. Standalone names are excluded:
  // the admin has already ruled "this is a real person, nothing to merge",
  // which is what lets this queue actually drain to empty. They stay in
  // `identities` (so they remain merge targets) and get their own section.
  const unmatched=canonicalRows.filter(row=>row.kind==="proxy"&&!row.standalone&&!(groupsByKey[_identityMapKey(row.kind,row.user_id,row.proxy_name)]||[]).length);

  // ── Review & merge: one unified, prioritized list (replaces the old
  // separate "Suggested merges" + "Unmatched proxy names" sections) —
  // exact matches first, then fuzzy suggestions (closer first), then
  // everything else by recency/frequency. See _buildUnifiedReviewRows.
  // Two lists, so the number that matters is obvious:
  //   Needs review — a likely match was found; merge it or say "not a match".
  //   No likely match — almost always one-off guests; collapsed, still
  //   reachable (✅ guest / 🗑 / merge by hand) so the queue drains to empty.
  // "Has a suggestion" is the same rule services.identity.review_queue uses
  // for the menu badge and /group_health, so the counts agree.
  const allReviewRows=_buildUnifiedReviewRows(unmatched,suggestions);
  const reviewRows=allReviewRows.filter(r=>r.suggestion);
  const noMatchRows=allReviewRows.filter(r=>!r.suggestion);
  _mergePendingCount=reviewRows.length;
  _syncMergeBadge();
  const SHOW_N=12;
  // exact_first_name is deliberately NOT given the same strong "chip-in"
  // styling as exact_username/exact_proxy — first names commonly collide
  // across different real people in the same group (see the confidence
  // assignment in services/identity.list_suggestions), so it's rendered
  // at the same "weaker signal" tier as a fuzzy "close" match instead of
  // looking equally certain to an admin skimming this list.
  const CONF_LABEL={exact_username:"✓ username match",exact_first_name:"≈ same first name",
                     exact_proxy:"✓ exact match",close:"≈ close spelling"};
  const STRONG_CONF=new Set(["exact_username","exact_proxy"]);
  const rowHtml=r=>{
    const{row,suggestion,otherLabel}=r;
    const confBadge=suggestion
      ?`<span class="itm-conf-badge ${STRONG_CONF.has(suggestion.confidence)?"chip-in":"chip-maybe"}">${CONF_LABEL[suggestion.confidence]}</span>`
      :"";
    const metaBits=[`${row.proxy_count||0}×`];
    if(row.proxy_last_seen)metaBits.push(_relTime(row.proxy_last_seen));
    const metaBadge=`<span class="itcount${(row.proxy_count||0)>3?" hot":""}">${esc(metaBits.join(" · "))}</span>`;
    const title=suggestion?`${esc(row.proxy_name)} ↔ ${esc(otherLabel)}`:esc(row.proxy_name);
    const mergeBtn=suggestion
      ?`<button class="id-change" title="Merge these" data-on-click="doMergeIdentity" data-args="${rcArgs(suggestion.alias_proxy_name,suggestion.candidate_kind,suggestion.candidate_user_id??null,suggestion.candidate_proxy_name??null)}">🔗</button>`
      :"";
    const dismissBtn=suggestion
      ?`<button class="id-change" title="Not a match" data-on-click="doDismissSuggestion" data-args="${rcArgs(_suggestionsCache.indexOf(suggestion))}">✕</button>`
      :"";
    // The "nothing to merge, and that's fine" exit — distinct from 🗑,
    // which throws the name away. Keeps it as a future merge target.
    const standaloneBtn=`<button class="id-change" title="'${esc(row.proxy_name)}' is a real person with no Telegram account — stop asking" data-on-click="doMarkStandalone" data-args="${rcArgs(row.proxy_name)}">✅</button>`;
    return `<div class="sched-item">
      <div class="sched-item-info">
        <div class="sched-item-title">${title}</div>
        <div class="sched-item-time">${confBadge}${metaBadge}</div>
      </div>
      <div style="display:flex;gap:6px;flex-shrink:0">
        ${mergeBtn}${dismissBtn}${standaloneBtn}
        <button class="id-change" title="'${esc(row.proxy_name)}' is invalid/garbage — discard it" data-on-click="doDiscardIdentity" data-args="${rcArgs(row.proxy_name)}">🗑</button>
      </div>
    </div>`;
  };
  const listHtml=rows=>{
    const vis=rows.slice(0,SHOW_N), extra=rows.slice(SHOW_N);
    let h=vis.map(rowHtml).join("");
    if(extra.length){
      h+=`<div class="alias-extra hidden">${extra.map(rowHtml).join("")}</div>`;
      h+=`<button class="alias-more-btn" data-on-click="_toggleExtraAliases" data-args="${rcArgs(RC_THIS)}">+${extra.length} more</button>`;
    }
    return h;
  };
  const hdr="font-size:.78rem;font-weight:600;color:var(--sub);margin-bottom:6px;cursor:pointer;display:flex;align-items:center;gap:6px;user-select:none";
  html+=`<div style="${hdr}" data-on-click="toggleIdentityUnmatched">
    <span id="im-unmatched-chevron">${_identityUnmatchedOpen?"▲":"▼"}</span>Needs review (${reviewRows.length} pending)
  </div>`;
  html+=`<div id="im-unmatched-body" class="${_identityUnmatchedOpen?"":"hidden"}">`;
  html+=reviewRows.length
    ?`<div style="font-size:.72rem;color:var(--sub);margin-bottom:6px">Each name looks like someone already known. 🔗 merge, or ✕ not a match.</div>`+listHtml(reviewRows)
    :`<div class="sched-empty">✅ Nothing pending — every guest name with a likely match has been dealt with.</div>`;
  html+=`</div>`;
  if(noMatchRows.length){
    html+=`<div style="${hdr};margin-top:14px" data-on-click="toggleIdentityNoMatch">
      <span id="im-nomatch-chevron">${_identityNoMatchOpen?"▲":"▼"}</span>No likely match (${noMatchRows.length})
    </div>`;
    html+=`<div id="im-nomatch-body" class="${_identityNoMatchOpen?"":"hidden"}">`;
    html+=`<div style="font-size:.72rem;color:var(--sub);margin-bottom:6px">Probably one-off guests. ✅ keep as a guest, 🗑 if it's junk, or merge by hand below if you know who it is.</div>`;
    html+=listHtml(noMatchRows);
    html+=`</div>`;
  }

  // Dense 3-column table: Canonical | Count | Aliases (a proxy canonical
  // carries a "Proxy" tag under its name — a separate Type column used to be
  // hidden on phones, and a display:none cell shifts every later cell one
  // <col> left, squeezing the header into "COUNTALIASES"). Only rows
  // that actually have ≥1 alias — never-merged real members and bare
  // proxies have nothing to review here, so they're left out entirely
  // instead of cluttering the table with empty rows. Aliases render as
  // pills with their own inline ✕ (unmerge that one alias directly, no
  // dropdown/selection step); past 3 pills the rest collapse behind a
  // "+N more" toggle so one person with many aliases doesn't blow out
  // their row's height, and Count is highlighted once it crosses that
  // same threshold as a quick "worth a second look" signal.
  html+=`<div style="font-size:.78rem;font-weight:600;color:var(--sub);margin:14px 0 6px">Identities</div>`;
  if(!mergedRows.length){
    html+=`<div class="sched-empty">No merges yet — use Review & merge above or pick manually below.</div>`;
  }else{
    html+=`<div class="identity-tbl-wrap"><table class="identity-tbl">
      <colgroup><col class="c-name"><col class="c-count"><col class="c-aliases"></colgroup>
      <thead><tr><th>Canonical</th><th>Count</th><th>Aliases</th></tr></thead>
      <tbody>`;
    html+=mergedRows.map(({row,aliases})=>{
      const vis=aliases.slice(0,3), extra=aliases.slice(3);
      const cell=vis.map(pill).join("")
        +(extra.length?`<span class="alias-extra hidden">${extra.map(pill).join("")}</span><button class="alias-more-btn" data-on-click="_toggleExtraAliases" data-args="${rcArgs(RC_THIS)}">+${extra.length} more</button>`:"");
      return `<tr>
        <td class="itn">${esc(row.display_name)}${row.kind==="proxy"?'<span class="itn-tag proxy itn-tag-m">Proxy</span>':""}</td>
        <td class="itcount${aliases.length>3?" hot":""}">${aliases.length}</td>
        <td>${cell}</td>
      </tr>`;
    }).join("");
    html+=`</tbody></table></div>`;
  }

  // Confirmed real people with no Telegram account. Out of the review
  // queue, but still live identities — restoring one puts it straight back
  // in the queue, and it stays pickable as a merge target either way.
  if(standalone.length){
    html+=`<div style="font-size:.78rem;font-weight:600;color:var(--sub);margin:14px 0 6px;cursor:pointer;display:flex;align-items:center;gap:6px;user-select:none" data-on-click="toggleIdentityStandalone">
      <span id="im-standalone-chevron">${_identityStandaloneOpen?"▲":"▼"}</span>✅ Standalone people (${standalone.length})
    </div>`;
    html+=`<div id="im-standalone-body" class="${_identityStandaloneOpen?"":"hidden"}">`;
    html+=`<div style="font-size:.72rem;color:var(--sub);margin-bottom:6px">No Telegram account — still valid merge targets if a similar name turns up later.</div>`;
    html+=standalone.map(name=>`
      <span class="alias-pill">${esc(name)}<span class="alias-pill-x" title="Put back in the review queue" data-on-click="doUnmarkStandalone" data-args="${rcArgs(name)}">✕</span></span>`).join("");
    html+=`</div>`;
  }

  if(discarded.length){
    html+=`<div style="font-size:.78rem;font-weight:600;color:var(--sub);margin:14px 0 6px;cursor:pointer;display:flex;align-items:center;gap:6px;user-select:none" data-on-click="toggleIdentityDiscarded">
      <span id="im-discarded-chevron">${_identityDiscardedOpen?"▲":"▼"}</span>🗑 Discarded (${discarded.length})
    </div>`;
    html+=`<div id="im-discarded-body" class="${_identityDiscardedOpen?"":"hidden"}">`;
    html+=`<div class="discarded-grid">`;
    html+=discarded.map(name=>`
      <label style="display:flex;align-items:center;gap:5px;font-size:.8rem;color:var(--sub);min-width:0;padding:2px 0;cursor:pointer">
        <input type="checkbox" class="im-discard-cb" value="${esc(name)}" style="flex-shrink:0">
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(name)}">${esc(name)}</span>
      </label>`).join("");
    html+=`</div>`;
    html+=`<button class="id-change" style="margin-top:8px" data-on-click="doUndiscardSelected">↩ Restore selected</button>`;
    html+=`</div>`;
  }

  // Manual merge: FROM picker only offers unmerged proxies (a proxy that's
  // already an alias can't itself be re-picked as FROM without unmerging
  // first) that aren't confirmed standalone people — a standalone name is
  // a settled identity, so it may be merged INTO but never folded away
  // from here (restore it from the Standalone section first if that's
  // really the intent). TO picker excludes whatever's currently picked as
  // FROM (see _onImAliasChange) so the same identity can never appear on
  // both sides. Both pickers are searchable comboboxes (mounted below,
  // after the HTML is in the DOM) rather than native <select> — see
  // _mountCombo.
  const aliasProxies=identities.filter(i=>i.kind==="proxy"&&!i.merged_into&&!i.standalone);

  html+=`<div style="font-size:.78rem;font-weight:600;color:var(--sub);margin:14px 0 6px">Merge manually</div>`;
  if(!aliasProxies.length){
    html+=`<div class="sched-empty">No unmerged proxy names to merge.</div>`;
  }else{
    html+=`
      <div class="im-combo" style="margin-bottom:8px">
        <input type="text" id="im-alias-search" class="im-combo-input" placeholder="Search proxy names…" autocomplete="off">
        <input type="hidden" id="im-alias-select">
        <div class="im-combo-list hidden" id="im-alias-list"></div>
      </div>
      <div style="font-size:.75rem;color:var(--sub);margin-bottom:4px">merges into →</div>
      <div class="im-combo" style="margin-bottom:10px">
        <input type="text" id="im-target-search" class="im-combo-input" placeholder="Search members/proxies…" autocomplete="off">
        <input type="hidden" id="im-target-select">
        <div class="im-combo-list hidden" id="im-target-list"></div>
      </div>
      <button class="btn btn-primary" style="width:100%;padding:9px" data-on-click="doMergeIdentityManual">🔗 Merge</button>`;
  }

  body.innerHTML=html;

  if(aliasProxies.length){
    const aliasOpts=aliasProxies.map(i=>({value:i.proxy_name,label:`${i.display_name} (proxy)`}));
    const aliasCombo=_mountCombo({
      searchId:"im-alias-search",hiddenId:"im-alias-select",listId:"im-alias-list",
      options:aliasOpts,
      onSelect:value=>window._onImAliasChange(value),
    });
    aliasCombo.setSelected(aliasOpts[0]);

    const targetOpts=_buildTargetOptions((aliasOpts[0].value||"").toLowerCase());
    _imTargetCombo=_mountCombo({
      searchId:"im-target-search",hiddenId:"im-target-select",listId:"im-target-list",
      options:targetOpts,
    });
    _imTargetCombo.setSelected(targetOpts[0]||null);
  }else{
    _imTargetCombo=null;
  }
}

window.doMergeIdentity=async function(aliasProxyName,candidateKind,candidateUserId,candidateProxyName){
  if(!await _confirmAction(`Merge "${aliasProxyName}" into this identity? Their stats and dues history will combine.`))return;
  try{
    const payload={id_token:_idToken,alias_proxy_name:aliasProxyName};
    if(candidateKind==="user")payload.canonical_user_id=candidateUserId;
    else payload.canonical_proxy_name=candidateProxyName;
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/identities/merge`,{
      method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload),
      signal:AbortSignal.timeout(10000),
    });
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to merge");
    toast(`🔗 Merged "${aliasProxyName}"`,2500);
    _identitiesCache=null;
    await loadIdentityMerge();
  }catch(e){toast(e.message||"Could not merge",4000);}
};

window.doMergeIdentityManual=async function(){
  const alias=document.getElementById("im-alias-select").value;
  const target=document.getElementById("im-target-select").value;
  if(!alias||!target)return;
  const candidateKind=target.startsWith("u:")?"user":"proxy";
  const candidateUserId=candidateKind==="user"?parseInt(target.slice(2),10):null;
  const candidateProxyName=candidateKind==="proxy"?target.slice(2):null;
  await window.doMergeIdentity(alias,candidateKind,candidateUserId,candidateProxyName);
};

window.doUnmergeIdentity=async function(aliasProxyName){
  if(!await _confirmAction(`Unmerge "${aliasProxyName}"? Its stats/dues will show separately again.`))return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/identities/unmerge`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,alias_proxy_name:aliasProxyName}),
      signal:AbortSignal.timeout(10000),
    });
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to unmerge");
    toast(`✂️ Unmerged "${aliasProxyName}"`,2500);
    _identitiesCache=null;
    await loadIdentityMerge();
  }catch(e){toast(e.message||"Could not unmerge",4000);}
};

window.doDismissSuggestion=async function(index){
  const s=(_suggestionsCache||[])[index];
  if(!s)return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/identities/suggestions/dismiss`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({
        id_token:_idToken,alias_proxy_name:s.alias_proxy_name,
        candidate_user_id:s.candidate_kind==="user"?s.candidate_user_id:null,
        candidate_proxy_name:s.candidate_kind==="proxy"?s.candidate_proxy_name:null,
      }),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to dismiss");
    _suggestionsCache=_suggestionsCache.filter((_,i)=>i!==index);
    renderIdentityMerge();
  }catch(e){toast(e.message||"Could not dismiss",4000);}
};

window.doDiscardIdentity=async function(aliasProxyName){
  if(!await _confirmAction(`Discard "${aliasProxyName}"? It won't show up in suggestions or the merge picker anymore (this is reversible).`))return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/identities/discard`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,alias_proxy_name:aliasProxyName}),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to discard");
    toast(`🗑 Discarded "${aliasProxyName}"`,2500);
    _identitiesCache=null;
    await loadIdentityMerge();
  }catch(e){toast(e.message||"Could not discard",4000);}
};

window.doUndiscardIdentity=async function(aliasProxyName){
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/identities/undiscard`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,alias_proxy_name:aliasProxyName}),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to restore");
    toast(`↩ Restored "${aliasProxyName}"`,2500);
    _identitiesCache=null;
    await loadIdentityMerge();
  }catch(e){toast(e.message||"Could not restore",4000);}
};

window.doMarkStandalone=async function(aliasProxyName){
  if(!await _confirmAction(`Mark "${aliasProxyName}" as a real person with no Telegram account? It leaves the review queue but stays available as a merge target if a similar name shows up later.`))return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/identities/standalone`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,alias_proxy_name:aliasProxyName}),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to mark standalone");
    toast(`✅ "${aliasProxyName}" marked standalone`,2500);
    _identitiesCache=null;
    await loadIdentityMerge();
  }catch(e){toast(e.message||"Could not mark standalone",4000);}
};

window.doUnmarkStandalone=async function(aliasProxyName){
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/identities/unstandalone`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,alias_proxy_name:aliasProxyName}),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to restore");
    toast(`↩ "${aliasProxyName}" back in review`,2500);
    _identitiesCache=null;
    _identityStandaloneOpen=true;
    await loadIdentityMerge();
  }catch(e){toast(e.message||"Could not restore",4000);}
};

window.toggleIdentityStandalone=function(){
  _identityStandaloneOpen=!_identityStandaloneOpen;
  const body=document.getElementById("im-standalone-body");
  const ch=document.getElementById("im-standalone-chevron");
  if(body)body.classList.toggle("hidden",!_identityStandaloneOpen);
  if(ch)ch.textContent=_identityStandaloneOpen?"▲":"▼";
};

window.toggleIdentityDiscarded=function(){
  _identityDiscardedOpen=!_identityDiscardedOpen;
  const body=document.getElementById("im-discarded-body");
  const ch=document.getElementById("im-discarded-chevron");
  if(body)body.classList.toggle("hidden",!_identityDiscardedOpen);
  if(ch)ch.textContent=_identityDiscardedOpen?"▲":"▼";
};

window.doUndiscardSelected=async function(){
  const names=[...document.querySelectorAll(".im-discard-cb:checked")].map(cb=>cb.value);
  if(!names.length){toast("Select at least one to restore",2500);return;}
  try{
    const results=await Promise.all(names.map(name=>fetch(`/api/v1/web/group/${URL_TOKEN}/identities/undiscard`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,alias_proxy_name:name}),
      signal:AbortSignal.timeout(8000),
    })));
    const failed=results.filter(r=>!r.ok).length;
    if(failed)toast(`Restored ${names.length-failed}/${names.length} — ${failed} failed`,3500);
    else toast(`↩ Restored ${names.length}`,2500);
    _identitiesCache=null;
    _identityDiscardedOpen=true;
    await loadIdentityMerge();
  }catch(e){toast(e.message||"Could not restore selected",4000);}
};

// ── Modal helper ──────────────────────────────────────────────────────────
// opts: { confirmLabel?: string, hideInput?: bool }
const _duesModalChoice=()=>document.getElementById("dm-choice")?.value||"";
function _showDuesModal(title,sublabel,defaultVal,onConfirm,opts={}){
  let m=document.getElementById("dues-confirm-modal");
  if(!m){
    m=document.createElement("div");m.id="dues-confirm-modal";
    m.innerHTML=`<div class="dues-modal-sheet">
      <div class="dues-modal-title" id="dm-title"></div>
      <div class="dues-modal-sub" id="dm-sub"></div>
      <input class="dues-modal-input" id="dm-input" type="text" inputmode="decimal"/>
      <label class="dues-modal-sub hidden" id="dm-choice-lbl" for="dm-choice"></label>
      <select class="dues-modal-input hidden" id="dm-choice"></select>
      <input class="dues-modal-input hidden" id="dm-reason" type="text" maxlength="200" placeholder="Reason (optional)"/>
      <div class="dues-modal-btns">
        <button class="btn btn-secondary" data-on-click="uiHide" data-args="${rcArgs('dues-confirm-modal')}">Cancel</button>
        <button class="btn btn-primary" id="dm-confirm-btn">Confirm</button>
      </div>
    </div>`;
    document.body.appendChild(m);
  }
  document.getElementById("dm-title").textContent=title;
  document.getElementById("dm-sub").textContent=sublabel;
  const inp=document.getElementById("dm-input");
  const hideInput=!!opts.hideInput;
  inp.classList.toggle("hidden",hideInput);
  inp.inputMode=opts.text?"text":"decimal";
  inp.maxLength=opts.text?40:200;
  inp.placeholder=opts.placeholder||"";
  if(!hideInput){inp.value=defaultVal;inp.focus();}
  const ch=document.getElementById("dm-choice"),chl=document.getElementById("dm-choice-lbl");
  ch.classList.toggle("hidden",!opts.choice);chl.classList.toggle("hidden",!opts.choice);
  chl.textContent=opts.choice?opts.choice.label:"";
  ch.innerHTML=opts.choice?opts.choice.options.map(([v,l])=>`<option value="${esc(v)}">${esc(l)}</option>`).join(""):"";
  const rsn=document.getElementById("dm-reason");
  if(rsn){rsn.classList.toggle("hidden",!opts.reason);rsn.value="";}
  const confirmLabel=opts.confirmLabel||"Confirm";
  const btn=document.getElementById("dm-confirm-btn");
  // A success leaves the button disabled ("…") as the sheet closes; without
  // this the NEXT action's Confirm did nothing until the page was reloaded.
  btn.disabled=false;
  btn.textContent=confirmLabel;
  m.classList.remove("hidden");
  if(!hideInput)setTimeout(()=>inp.focus(),50);
  btn.onclick=async()=>{
    btn.disabled=true;btn.textContent="…";
    try{await onConfirm(hideInput?null:inp.value,rsn?rsn.value.trim():"");m.classList.add("hidden");}
    catch(e){toast(e.message||"Failed.",4000);btn.disabled=false;btn.textContent=confirmLabel;}
  };
}

// ── Entry point ────────────────────────────────────────────────────────────
// Waits for a pending weblogin redemption (see _weblogInRedeemPromise above)
// so load() doesn't run against a stale/absent _idToken while that's still
// in flight — a no-op .then(load) when there's nothing to wait for.
if(URL_TOKEN&&(URL_MODE==="join"||URL_MODE==="group")){
  if(_weblogInRedeemPromise)_weblogInRedeemPromise.then(load);
  else load();
}else{
  // No token in URL — show the home screen. This is also where Telegram's
  // menu button lands (it carries no chat context), so the boot below signs
  // in from initData and fills the group list from the server.
  renderHomeScreen();
  _bootHome().catch(()=>{});
}


// ── Ghost review (web half of the after-game "who ghosted?" prompt) ────────
// The prompt only ever existed in Telegram. Answering it is what FORGIVES
// everyone who turned up, so an admin who lives on this page had no way to
// clear absences and the reconfirm prompt slowly followed people around.
let _ghostSessions=null,_ghostSel={},_ghostShowOut={},_lateSel={};

async function loadGhostReview(){
  const body=document.getElementById("ghost-review-body");
  if(!body||!_idToken)return;
  body.innerHTML='<div class="sched-empty">Loading…</div>';
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/ghost/sessions`,
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to load");
    const d=await res.json();
    _ghostSessions=d;
    _ghostSel={};_ghostShowOut={};_lateSel={};
    renderGhostReview();
  }catch(e){
    body.innerHTML=`<div class="sched-empty">${esc(e.message||"Could not load")}</div>`;
  }
}

function _ghostKey(c){return c.proxy_name?("p:"+c.proxy_name):("u:"+c.user_id);}

function renderGhostReview(){
  const body=document.getElementById("ghost-review-body");
  if(!body||!_ghostSessions)return;
  const {sessions,ghost_tracking_enabled,autoforgive_days}=_ghostSessions;

  _syncGhostBadge();

  if(!ghost_tracking_enabled){
    body.innerHTML=`<div class="adm-row-s">Ghost tracking is off for this group, so there is nothing to review. Turn it on under Group settings if you want to track who doesn't turn up.</div>`;
    return;
  }
  if(!sessions.length){
    body.innerHTML=`<div class="sched-empty">Nothing waiting — every finished game has been reviewed. 🎉</div>`;
    return;
  }

  body.innerHTML=`<div class="adm-row-s" style="margin-bottom:12px">
    Tick anyone who didn't turn up, or tap ⏰ for anyone who came late — everyone
    else counts as on time. Everyone you leave unticked gets one past
    absence forgiven — that's what answering this actually does, so it's worth
    doing even when nobody ghosted.${autoforgive_days?` Unreviewed games are treated as "everyone attended" after ${autoforgive_days} days.`:""}
  </div>`+sessions.map(s=>_ghostSessionHtml(s)).join("");
}

function _ghostSessionHtml(s){
  const sel=_ghostSel[s.rollcall_id]||(_ghostSel[s.rollcall_id]=new Set());
  const late=_lateSel[s.rollcall_id]||(_lateSel[s.rollcall_id]=new Set());
  const showOut=!!_ghostShowOut[s.rollcall_id];
  const stayed=s.candidates.filter(c=>!c.was_out);
  const dropped=s.candidates.filter(c=>c.was_out);
  const when=s.ended_at?new Date(s.ended_at.endsWith("Z")?s.ended_at:s.ended_at+"Z"):null;
  const whenStr=when&&!isNaN(when)?when.toLocaleDateString(undefined,{weekday:"short",month:"short",day:"numeric"}):"";

  // Charged the no-show penalty for this game: already a no-show, stays one.
  s.candidates.forEach(c=>{if(c.recorded){sel.add(_ghostKey(c));late.delete(_ghostKey(c));}});
  const row=c=>{
    const k=_ghostKey(c);
    const on=sel.has(k);
    if(c.recorded)return `<label class="gr-row on">
      <input type="checkbox" checked disabled aria-label="${esc(c.name)} — already a no-show"/>
      <span class="gr-name">${esc(c.name)}</span>
      <span class="gr-tag">no-show penalty</span>
    </label>`;
    return `<label class="gr-row${on?" on":""}">
      <input type="checkbox" ${on?"checked":""}
             data-on-change="toggleGhostPick" data-args="${rcArgs(s.rollcall_id,k)}"/>
      <span class="gr-name">${esc(c.name)}</span>
      ${c.was_out?'<span class="gr-tag">was OUT</span>'
        :`<button type="button" class="gr-late${late.has(k)?" on":""}" title="Came late"
                  data-on-click="toggleLatePick" data-args="${rcArgs(s.rollcall_id,k)}">⏰${late.has(k)?" late":""}</button>`}
    </label>`;
  };

  // Drop-outs stay behind a disclosure: the normal question is "who said IN
  // and didn't come", and someone who told you they were out is only a
  // no-show if it was too late to replace them. That's a judgement call, so
  // it shouldn't be pre-mixed into the list.
  const dropHtml=dropped.length?(showOut
    ? `<div class="gr-sub">Dropped out late</div>${dropped.map(row).join("")}
       <button class="gr-more" data-on-click="toggleGhostOut" data-args="${rcArgs(s.rollcall_id)}">Hide late drop-outs</button>`
    : `<button class="gr-more" data-on-click="toggleGhostOut" data-args="${rcArgs(s.rollcall_id)}">＋ Someone who dropped out late (${dropped.length})</button>`
  ):"";

  return `<div class="gr-card">
    <div class="gr-hdr">
      <span class="gr-title">${esc(s.title)}</span>
      ${whenStr?`<span class="gr-when">${esc(whenStr)}</span>`:""}
    </div>
    ${stayed.length?stayed.map(row).join(""):'<div class="adm-row-s">Nobody was on the IN list.</div>'}
    ${dropHtml}
    <div class="gr-actions">
      <button class="btn btn-primary" style="flex:1" data-on-click="submitGhostReview" data-args="${rcArgs(s.rollcall_id)}">
        ${sel.size||late.size?[sel.size?`${sel.size} no-show${sel.size>1?"s":""}`:"",late.size?`${late.size} late`:""].filter(Boolean).join(" · ")+" — save":"Everyone on time"}
      </button>
    </div>
  </div>`;
}

window.toggleGhostPick=function(rcId,key){
  const sel=_ghostSel[rcId]||(_ghostSel[rcId]=new Set());
  if(sel.has(key))sel.delete(key);else{sel.add(key);(_lateSel[rcId]||new Set()).delete(key);}
  renderGhostReview();
};

// ⏰ beside a player: came late (services/late_arrivals). Late and a no-show
// exclude each other, as in the Telegram review.
window.toggleLatePick=function(rcId,key){
  const late=_lateSel[rcId]||(_lateSel[rcId]=new Set());
  if(late.has(key))late.delete(key);else{late.add(key);(_ghostSel[rcId]||new Set()).delete(key);}
  renderGhostReview();
};

window.toggleGhostOut=function(rcId){
  _ghostShowOut[rcId]=!_ghostShowOut[rcId];
  renderGhostReview();
};

window.submitGhostReview=async function(rcId){
  if(!_idToken)return;
  const sel=[..._ghostSel[rcId]||[]];
  const names=sel.filter(k=>k.startsWith("p:")).map(k=>k.slice(2));
  const ids=sel.filter(k=>k.startsWith("u:")).map(k=>parseInt(k.slice(2),10)).filter(n=>!isNaN(n));
  const late=[..._lateSel[rcId]||[]];
  const lateNames=late.filter(k=>k.startsWith("p:")).map(k=>k.slice(2));
  const lateIds=late.filter(k=>k.startsWith("u:")).map(k=>parseInt(k.slice(2),10)).filter(n=>!isNaN(n));
  const msg=sel.length
    ? `Record ${sel.length} no-show${sel.length>1?"s":""}? Everyone else gets one past absence forgiven.`
    : "Mark everyone as having turned up? Each of them gets one past absence forgiven.";
  if(!await _confirmAction(msg))return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/ghost/review`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,rollcall_id:rcId,
                           ghost_user_ids:ids,ghost_proxy_names:names,
                           late_user_ids:lateIds,late_proxy_names:lateNames}),
      signal:AbortSignal.timeout(10000),
    });
    if(!res.ok){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"Failed");}
    const d=await res.json();
    toast((d.ghosts?`👻 ${d.ghosts} recorded · ${d.forgiven} forgiven`
                   :`✅ All present · ${d.forgiven} forgiven`)+(d.late?` · ⏰ ${d.late} late`:""),3500);
    await loadGhostReview();
  }catch(e){toast(e.message||"Could not save the review",4000);}
};

// A number on the menu entry, so a pending review is visible without opening
// the panel — an unanswered review is the thing that quietly keeps people on
// the reconfirm prompt, and nothing used to surface it here at all.
function _syncGhostBadge(){
  const item=document.getElementById("adm-mi-ghost");
  const badge=document.getElementById("adm-ghost-badge");
  if(!item||!badge)return;
  const n=(_ghostSessions&&_ghostSessions.ghost_tracking_enabled)
    ?(_ghostSessions.sessions||[]).length:0;
  item.classList.remove("hidden");
  badge.textContent=n?String(n):"›";
  badge.classList.toggle("gr-badge",!!n);
  _syncAdminTodo();
}

// Merge identities: how many guest names look like someone already known —
// on the menu entry, so "how many are pending" is known without opening it.
function _syncMergeBadge(){
  const badge=document.getElementById("adm-merge-badge");
  if(!badge)return;
  badge.textContent=_mergePendingCount?String(_mergePendingCount):"›";
  badge.classList.toggle("gr-badge",!!_mergePendingCount);
  _syncAdminTodo();
}

// The landing-page to-do card. Same counts as the menu badges, so the two
// can never disagree; each row jumps straight to the panel that clears it.
function _pendingGhostCount(){
  return (_ghostSessions&&_ghostSessions.ghost_tracking_enabled)
    ?(_ghostSessions.sessions||[]).length:0;
}
function _syncAdminTodo(){
  const card=document.getElementById("admin-todo-card");
  const dot=document.getElementById("vn-admin-dot");
  const rows=[];
  if(_isWebAdmin){
    const m=_mergePendingCount, g=_pendingGhostCount();
    if(m)rows.push({ico:"🧬",sec:"merge",btn:"Review",
      text:`${m} guest name${m>1?"s look":" looks"} like someone already in the group`});
    if(g)rows.push({ico:"👻",sec:"ghost",btn:"Review",
      text:`${g} game${g>1?"s":""} waiting for a no-show review`});
  }
  if(dot)dot.classList.toggle("hidden",!rows.length);
  if(!card)return;
  card.classList.toggle("hidden",!rows.length);
  card.innerHTML=rows.length
    ?`<div class="todo-hdr">🛠 Needs an admin</div>`+rows.map(r=>
      `<div class="todo-row"><span class="todo-t">${r.ico} ${esc(r.text)}</span>`+
      `<button class="btn btn-secondary todo-btn" data-on-click="openAdminTodo" data-args="${rcArgs(r.sec)}">${esc(r.btn)}</button></div>`).join("")
    :"";
}
window.openAdminTodo=function(sec){
  showView("admin");
  openAdminSection(sec);
};
async function _peekMergeQueue(){
  if(!_idToken||!_isWebAdmin)return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/identities/suggestions`,
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)return;
    _mergePendingCount=(await res.json()).pending_count||0;
    _syncMergeBadge();
  }catch(_){}
}

// Pull the pending count once admin status is known, so the badge is there
// before anyone opens the panel.
async function _peekGhostReview(){
  if(!_idToken||!_isWebAdmin)return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/ghost/sessions`,
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(6000)});
    if(!res.ok)return;
    _ghostSessions=await res.json();
    _syncGhostBadge();
  }catch(_){}
}


// ── Owners & admins ───────────────────────────────────────────────────────
// Every grant used to be equal — there was no owner. Roles matter once a
// group stops asking Telegram who its admins are; they're surfaced now, while
// Telegram is still the authority, because after that switch nobody would
// have standing to grant ownership to anyone.
let _adminsData=null;

async function loadHealthPanel(){
  const body=document.getElementById("health-body");
  if(!body||!_idToken)return;
  body.innerHTML='<div class="sched-empty">Loading…</div>';
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/health`,
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to load");
    const data=await res.json();
    const icon={ok:"✅",warn:"⚠️",info:"ℹ️"};
    const head=data.warnings?`${data.warnings} thing${data.warnings>1?"s":""} need attention`:"All good";
    body.innerHTML=`<div class="adm-row-t" style="margin-bottom:8px">${esc(head)}</div>`+
      data.items.map(i=>`<div class="adm-row" style="align-items:flex-start"><div>`+
        `<div class="adm-row-t">${icon[i.level]||""} ${esc(i.text)}</div>`+
        (i.fix?`<div class="adm-row-s">→ ${esc(i.fix)}</div>`:"")+`</div></div>`).join("");
  }catch(e){
    body.innerHTML=`<div class="sched-empty">${esc(e.message||"Could not load")}</div>`;
  }
}

async function loadAdminsPanel(){
  const body=document.getElementById("admins-body");
  if(!body||!_idToken)return;
  body.innerHTML='<div class="sched-empty">Loading…</div>';
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/admins`,
      {headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed to load");
    _adminsData=await res.json();
    renderAdminsPanel();
  }catch(e){
    body.innerHTML=`<div class="sched-empty">${esc(e.message||"Could not load")}</div>`;
  }
}

function renderAdminsPanel(){
  const body=document.getElementById("admins-body");
  if(!body||!_adminsData)return;
  const {admins,you_are_owner,admin_source}=_adminsData;

  const source=admin_source==="local"
    ? `This group manages its own admin list.`
    : `Admins come from Telegram — whoever is an admin of the group is an admin here.`;

  const owners=admins.filter(a=>a.role==="owner").length;

  body.innerHTML=`<div class="adm-row-s" style="margin-bottom:12px">${source}${
    you_are_owner?"":" Only an owner can change roles."}</div>`+
    admins.map(a=>{
      const isOwner=a.role==="owner";
      // The last owner can't be stepped down — a group with none is one
      // nobody can administer again. Say why rather than failing on click.
      const lastOwner=isOwner&&owners<=1;
      const btn=!you_are_owner?""
        :lastOwner?`<span class="gr-tag">only owner</span>`
        :`<button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem"
             data-on-click="setAdminRole" data-args="${rcArgs(a.tg_user_id,isOwner?'admin':'owner')}">${
             isOwner?"Step down":"Make owner"}</button>`+
          // Own admin list: an owner can also take admin away entirely.
          (admin_source==="local"&&!isOwner
            ?` <button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem"
                 data-on-click="removeLocalAdmin" data-args="${rcArgs(a.tg_user_id,a.tg_name||"")}">Remove</button>`:"");
      return `<div class="gr-row" style="cursor:default">
        <span class="gr-name">${esc(a.tg_name||("User "+a.tg_user_id))}${
          a.is_you?' <span class="gr-tag">you</span>':""}</span>
        ${isOwner?'<span class="gr-tag">👑 owner</span>':""}
        ${btn}
      </div>`;
    }).join("")+
    (admin_source==="local"&&you_are_owner
      ?`<button class="btn btn-primary" style="margin-top:12px;padding:8px 14px;font-size:.85rem" data-on-click="addLocalAdmin">＋ Add admin</button>
        <div id="add-admin-picker"></div>`:"")+
    (you_are_owner
      ?`<div style="margin-top:14px"><button class="btn btn-secondary" style="padding:8px 14px;font-size:.85rem" data-on-click="openAccountMerge">🧩 Merge two accounts</button>
        <div id="acct-merge-box"></div></div>`:"");
}

// Groups that keep their own admin list (every web-only group): the owner
// picks who else administers it. Telegram groups take this from Telegram.
async function _localAdminCall(path,userId){
  const res=await fetch(`${API_GROUP}/admins/${path}`,{method:"POST",
    headers:{"Content-Type":"application/json","X-Identity-Token":_idToken},
    body:JSON.stringify({user_id:userId}),signal:AbortSignal.timeout(8000)});
  if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Failed");
  await loadAdminsPanel();
}
window.addLocalAdmin=async function(){
  const box=document.getElementById("add-admin-picker");
  if(!box)return;
  box.innerHTML='<div class="sched-empty">Loading members…</div>';
  try{
    const res=await fetch(`${API_GROUP}/members`,{headers:{"X-Identity-Token":_idToken},signal:AbortSignal.timeout(8000)});
    if(!res.ok)throw new Error((await res.json().catch(()=>({}))).detail||"Couldn't load members");
    const admins=new Set((_adminsData?.admins||[]).map(a=>a.tg_user_id));
    const members=((await res.json()).members||[]).filter(m=>!admins.has(m.user_id));
    box.innerHTML=members.length
      ?members.map(m=>`<div class="gr-row" style="cursor:default"><span class="gr-name">${esc(m.first_name||m.username||("User "+m.user_id))}</span>
          <button class="btn btn-secondary" style="padding:6px 10px;font-size:.78rem" data-on-click="grantLocalAdmin" data-args="${rcArgs(m.user_id)}">Make admin</button></div>`).join("")
      :'<div class="sched-empty">Everyone in the group is already an admin — or nobody has joined yet. Share the group link.</div>';
  }catch(e){box.innerHTML=`<div class="sched-empty">${esc(e.message)}</div>`;}
};
window.grantLocalAdmin=async function(userId){
  try{await _localAdminCall("grant",userId);toast("Admin added",2500);}
  catch(e){toast(e.message||"Couldn't add them",4000);}
};
window.removeLocalAdmin=async function(userId,name){
  if(!await _confirmAction(`Remove ${name||"this person"} as an admin?`))return;
  try{await _localAdminCall("remove",userId);toast("Admin removed",2500);}
  catch(e){toast(e.message||"Couldn't remove them",4000);}
};

window.setAdminRole=async function(userId,role){
  if(!_idToken)return;
  const msg=role==="owner"
    ? "Make this person an owner? Owners can add and remove other owners."
    : "Step this owner down to admin?";
  if(!await _confirmAction(msg))return;
  try{
    const res=await fetch(`/api/v1/web/group/${URL_TOKEN}/admins/role`,{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id_token:_idToken,tg_user_id:userId,role}),
      signal:AbortSignal.timeout(8000),
    });
    if(!res.ok){const d=await res.json().catch(()=>({}));throw new Error(d.detail||"Failed");}
    _adminsData=await res.json();
    renderAdminsPanel();
    toast(role==="owner"?"👑 Owner added":"Stepped down to admin",2500);
  }catch(e){toast(e.message||"Could not change the role",4000);}
};


// ── Header group switcher ─────────────────────────────────────────────────
// Switching groups used to live inside the admin panel: admin-only, three
// taps deep, and framed as an admin action — but "wrong group" applies just
// as much to reading stats or casting a vote. It's a header control now, and
// it uses /portal/groups (every group you play in) rather than the admin-only
// list, so a member with two groups gets it too.
async function _loadHeaderGroups(){
  const wrap=document.getElementById("brand-group");
  const sel=document.getElementById("group-switch");
  if(!wrap||!sel||!IS_GROUP||!_idToken)return;
  try{
    // TWO sources, because neither is the whole picture:
    //   /portal/groups      groups you have VOTING HISTORY in
    //   /auth/admin/groups  groups you ADMINISTER
    // An admin who runs four groups but only plays in one appears in the
    // first list once — which hid the switcher from exactly the person most
    // likely to need it. The admin-panel switcher this replaced used the
    // second list, so using only the first was a narrowing.
    const hdrs={"X-Identity-Token":_idToken};
    // Kept for 5 minutes in this tab (per signed-in person): switching
    // groups is a page load, and each one asked both lists again.
    const CK="rc_hdr_groups",FIVE=300000;
    let cached=null;
    try{const c=JSON.parse(sessionStorage.getItem(CK)||"null");
      if(c&&c.who===_idToken.slice(-16)&&Date.now()-c.at<FIVE)cached=c;}catch(_){}
    const [mine,admin]=cached?[cached.mine,cached.admin]:await Promise.all([
      fetch("/api/v1/portal/groups",{headers:hdrs,signal:AbortSignal.timeout(8000)})
        .then(r=>r.ok?r.json():{groups:[],failed:1}).catch(()=>({groups:[],failed:1})),
      fetch("/api/v1/auth/admin/groups",{headers:hdrs,signal:AbortSignal.timeout(8000)})
        .then(r=>r.ok?r.json():{groups:[],failed:1}).catch(()=>({groups:[],failed:1})),
    ]);
    if(!cached&&!mine.failed&&!admin.failed){try{sessionStorage.setItem(CK,JSON.stringify({who:_idToken.slice(-16),at:Date.now(),mine,admin}));}catch(_){}}
    const byToken=new Map();
    [...(mine.groups||[]),...(admin.groups||[])].forEach(g=>{
      if(!g||!g.group_web_token)return;
      const prev=byToken.get(g.group_web_token)||{};
      byToken.set(g.group_web_token,{...prev,...g,
        // has_active_rollcall only comes from the portal list; don't let the
        // admin entry blank it out when it merges second.
        has_active_rollcall:prev.has_active_rollcall||g.has_active_rollcall});
    });
    const groups=[...byToken.values()];

    // The group you're in might not be in that list — it lists groups you've
    // VOTED in, and you can be looking at one you haven't yet.
    if(!groups.some(g=>g.group_web_token===URL_TOKEN)){
      groups.unshift({group_web_token:URL_TOKEN,
                      group_name:(groupData&&groupData.group_name)||"This group"});
    }
    // One group needs no switcher — a dropdown with a single entry is furniture.
    if(groups.length<2){wrap.classList.add("hidden");return;}

    groups.sort((a,b)=>String(a.group_name||"").localeCompare(String(b.group_name||"")));
    sel.innerHTML=groups.map(g=>
      `<option value="${esc(g.group_web_token)}"${g.group_web_token===URL_TOKEN?" selected":""}>${
        esc(g.group_name||"Group")}${g.has_active_rollcall&&g.group_web_token!==URL_TOKEN?" ●":""}</option>`
    ).join("");
    wrap.classList.remove("hidden");
    // Tell the bar it now has one more thing to fit. On a phone the wordmark
    // yields to it: "which group" is information you need, "ROLLCALL" is
    // decoration you're already looking at.
    document.getElementById("brand-bar")?.classList.add("has-group-switch");
  }catch(_){/* the switcher is a convenience — never block the page on it */}
}

window.onHeaderGroupChange=function(token){
  if(!token||token===URL_TOKEN)return;
  window.location.href=`/web/group/${encodeURIComponent(token)}`;
};

})();
