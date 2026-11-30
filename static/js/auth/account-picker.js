(() => {
  'use strict';
  let busy=false, observer, timer, pendingPop=false;
  const card=document.querySelector('.login-card');
  if(!card)return;
  const widgetUrl='https://telegram.org/js/telegram-widget.js?22';
  window.kurtexTelegramAuth=function(user){
    const form=document.getElementById('widget-auth-form');
    if(!form||busy)return;
    document.getElementById('widget-payload').value=JSON.stringify(user);
    document.getElementById('widget-remember').value=document.getElementById('remember-me').checked?'1':'0';
    form.requestSubmit();
  };
  function disconnectWidget(){
    if(observer)observer.disconnect();
    clearTimeout(timer);
  }
  function watchWidget(){
    disconnectWidget();
    const native=document.getElementById('telegramNative'), status=document.getElementById('telegramStatus'), retry=document.getElementById('telegramRetry'), widget=document.getElementById('telegramLogin');
    if(!native||!status||!retry||!widget)return;
    const ready=()=>{
      if(!native.querySelector('iframe'))return false;
      widget.classList.add('widget-ready');
      status.hidden=true;retry.hidden=true;
      return true;
    };
    observer=new MutationObserver(ready);
    observer.observe(native,{childList:true,subtree:true});
    if(!ready())timer=setTimeout(()=>{
      if(!ready()){status.textContent='Telegram sign-in unavailable';retry.hidden=false;}
    },7000);
  }
  function mountWidget(){
    const native=document.getElementById('telegramNative');
    if(!native)return;
    const source=native.querySelector('script');
    if(!source)return;
    const fresh=document.createElement('script');
    for(const attr of source.attributes)fresh.setAttribute(attr.name,attr.value);
    fresh.src=widgetUrl;
    native.replaceChildren(fresh);
  }
  function setup(){
    const flow=card.querySelector('.kurtex-account-flow'), manage=document.getElementById('manageAccounts');
    if(manage&&flow){
      flow.classList.add('manage-ready');
      manage.addEventListener('click',()=>{
        const active=flow.classList.toggle('is-managing');
        manage.setAttribute('aria-pressed',String(active));
        manage.querySelector('span').textContent=active?'Done':'Manage';
        manage.querySelector('i').className=active?'ph ph-check':'ph ph-pencil-simple';
        flow.querySelectorAll('.account-link').forEach(el=>{
          if(el.tagName==='BUTTON')el.disabled=active;
          else if(active)el.setAttribute('tabindex','-1');
          else el.removeAttribute('tabindex');
        });
      });
    }
    watchWidget();
    const retry=document.getElementById('telegramRetry');
    if(retry)retry.addEventListener('click',()=>{
      const widget=document.getElementById('telegramLogin'),status=document.getElementById('telegramStatus');
      if(!widget||!status)return;
      widget.classList.remove('widget-ready');status.textContent='Loading Telegram sign-in…';status.hidden=false;retry.hidden=true;
      disconnectWidget();watchWidget();mountWidget();
    });
  }
  function showError(){
    let msg=card.querySelector('.auth-nav-error');
    if(!msg){msg=document.createElement('div');msg.className='auth-error auth-nav-error';msg.setAttribute('role','alert');card.querySelector('.kurtex-account-flow').prepend(msg);}
    msg.textContent='Unable to complete this action. Please try again.';
  }
  async function navigate(url, options={}, push=true){
    if(busy)return;
    busy=true;
    card.setAttribute('aria-busy','true');
    let leaving=false;
    const current=card.querySelector('.kurtex-account-flow');
    const remember=current.querySelector('#remember-me');
    const rememberChoice=remember?remember.checked:null;
    try{
      const res=await fetch(url,{...options,credentials:'same-origin',cache:'no-store',headers:{'X-Kurtex-Login':'partial'}});
      if(!res.ok||new URL(res.url).origin!==location.origin)throw Error('navigation failed');
      if((res.headers.get('content-type')||'').includes('application/json')){
        const data=await res.json();
        if(typeof data.next_url!=='string')throw Error('missing destination');
        const destination=new URL(data.next_url,location.origin);
        if(destination.protocol!=='https:'&&destination.origin!==location.origin)throw Error('invalid destination');
        leaving=true;location.assign(destination.href);return;
      }
      const doc=new DOMParser().parseFromString(await res.text(),'text/html');
      const incoming=doc.querySelector('.kurtex-account-flow');
      if(!incoming)throw Error('missing account flow');
      disconnectWidget();
      // Keep the fleet background, header, card frame and footer mounted.
      // Swap the content only after the response is fully available.
      const nextRemember=incoming.querySelector('#remember-me');
      if(rememberChoice!==null&&nextRemember&&!incoming.querySelector('.selected-account'))nextRemember.checked=rememberChoice;
      current.replaceWith(incoming);
      if(push&&location.href!==res.url)history.pushState(null,'',res.url);
      setup();mountWidget();
      const heading=incoming.querySelector('h2');
      if(heading){heading.tabIndex=-1;heading.focus({preventScroll:true});}
    }catch(e){showError();}
    finally{
      if(!leaving){
        busy=false;card.removeAttribute('aria-busy');
        if(pendingPop){pendingPop=false;navigate(location.href,{},false);}
      }
    }
  }
  document.addEventListener('click',e=>{
    const link=e.target.closest('.kurtex-account-flow a[href],.topbar .brand[href]');
    if(!link||e.defaultPrevented||e.button!==0||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||link.target)return;
    const url=new URL(link.href,location.href);
    if(url.origin!==location.origin||url.pathname!=='/login')return;
    // Re-enter the official Telegram widget on a fresh document, not injected markup.
    if(url.searchParams.get('method')==='telegram'||(!url.searchParams.has('account')&&!url.searchParams.has('switch')&&!url.searchParams.has('method')))return;
    e.preventDefault();
    if(!link.closest('.is-managing')||!link.classList.contains('account-link'))navigate(url.href);
  });
  document.addEventListener('submit',e=>{
    const form=e.target;
    // Native Telegram login uses an ordinary browser POST/redirect, independent of the account picker.
    if(!form.matches('.remove-form,.forget-all,.account-login-form,.code-form'))return;
    e.preventDefault();
    if(busy)return;
    navigate(form.action,{method:'POST',body:new FormData(form)});
  });
  window.addEventListener('popstate',()=>{if(busy)pendingPop=true;else navigate(location.href,{},false);});
  setup();
})();
