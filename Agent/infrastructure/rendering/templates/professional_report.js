(function(){
  const progress = document.getElementById('progress');
  const links = Array.from(document.querySelectorAll('#railNav a, #mobileNav a'));
  const sections = Array.from(document.querySelectorAll('main section[id]'));
  const byId = new Map();
  links.forEach(link => {
    const id = link.getAttribute('href').slice(1);
    if (!byId.has(id)) byId.set(id, []);
    byId.get(id).push(link);
  });

  function updateProgress(){
    const max = document.documentElement.scrollHeight - window.innerHeight;
    const ratio = max > 0 ? Math.min(1, Math.max(0, window.scrollY / max)) : 0;
    progress.style.width = (ratio * 100).toFixed(2) + '%';
  }

  function setCurrent(id){
    links.forEach(link => link.removeAttribute('aria-current'));
    (byId.get(id) || []).forEach(link => link.setAttribute('aria-current', 'location'));
  }

  function syncCurrent(){
    const probe = window.scrollY + Math.min(window.innerHeight * 0.26, 240);
    let current = null;
    for (const section of sections){
      const top = section.getBoundingClientRect().top + window.scrollY;
      if (top <= probe) current = section.id;
    }
    if (current) setCurrent(current);
    else links.forEach(link => link.removeAttribute('aria-current'));
  }

  document.querySelectorAll('[data-print]').forEach(button => {
    button.addEventListener('click', () => window.print());
  });

  let ticking = false;
  window.addEventListener('scroll', () => {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(() => {
      updateProgress();
      syncCurrent();
      ticking = false;
    });
  }, { passive: true });
  updateProgress();
  syncCurrent();
})();