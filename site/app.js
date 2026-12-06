(() => {
  const nav = document.getElementById('nav');
  const navToggle = nav.querySelector('.nav-toggle');

  const onScroll = () => {
    nav.classList.toggle('scrolled', window.scrollY > 10);
  };
  onScroll();
  window.addEventListener('scroll', onScroll, { passive: true });

  const closeMenu = () => {
    nav.classList.remove('open');
    navToggle.setAttribute('aria-expanded', 'false');
    navToggle.setAttribute('aria-label', '打开菜单');
  };

  navToggle.addEventListener('click', () => {
    const open = nav.classList.toggle('open');
    navToggle.setAttribute('aria-expanded', String(open));
    navToggle.setAttribute('aria-label', open ? '关闭菜单' : '打开菜单');
  });

  nav.querySelectorAll('.nav-links a').forEach((link) => {
    link.addEventListener('click', closeMenu);
  });

  document.addEventListener('click', (event) => {
    if (!nav.contains(event.target)) closeMenu();
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') closeMenu();
  });

  /* 滚动揭示 */
  const reveals = Array.from(document.querySelectorAll('.reveal'));
  if ('IntersectionObserver' in window) {
    const observer = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (!entry.isIntersecting) return;
        entry.target.classList.add('in');
        observer.unobserve(entry.target);
      });
    }, { rootMargin: '0px 0px -8% 0px', threshold: 0.08 });
    reveals.forEach((el) => observer.observe(el));
  } else {
    reveals.forEach((el) => el.classList.add('in'));
  }

  /* 复制命令 */
  document.querySelectorAll('.copy-btn').forEach((button) => {
    button.addEventListener('click', async () => {
      const target = document.getElementById(button.dataset.copyTarget);
      if (!target) return;
      const text = target.textContent.trim();
      let ok = false;
      try {
        await navigator.clipboard.writeText(text);
        ok = true;
      } catch (error) {
        const area = document.createElement('textarea');
        area.value = text;
        area.setAttribute('readonly', '');
        area.style.position = 'fixed';
        area.style.opacity = '0';
        document.body.appendChild(area);
        area.select();
        try {
          ok = document.execCommand('copy');
        } catch (fallbackError) {
          ok = false;
        }
        area.remove();
      }
      if (!ok) return;

      const label = button.querySelector('span');
      const original = label.textContent;
      button.classList.add('copied');
      label.textContent = '已复制';
      window.setTimeout(() => {
        button.classList.remove('copied');
        label.textContent = original;
      }, 1600);
    });
  });

  /* 截图灯箱 */
  const dialog = document.getElementById('lightbox');
  const lightboxImage = document.getElementById('lightbox-img');
  const lightboxCaption = document.getElementById('lightbox-caption');

  document.querySelectorAll('.shot').forEach((shot) => {
    shot.addEventListener('click', () => {
      if (!dialog || typeof dialog.showModal !== 'function') {
        window.open(shot.dataset.img, '_blank', 'noopener');
        return;
      }
      const source = shot.querySelector('img');
      lightboxImage.src = shot.dataset.img;
      lightboxImage.alt = source ? source.alt : '';
      lightboxCaption.textContent = shot.dataset.caption || '';
      dialog.showModal();
    });
  });

  if (dialog) {
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) dialog.close();
    });
    dialog.querySelector('.lightbox-close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => {
      lightboxImage.src = '';
    });
  }

  /* 年份 */
  const year = document.getElementById('year');
  if (year) year.textContent = String(new Date().getFullYear());

  /* 首屏窗口的轻微视差（仅桌面 + 非减少动态） */
  const stage = document.querySelector('.hero-visual');
  const finePointer = window.matchMedia('(pointer: fine)').matches;
  const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (stage && finePointer && !reduceMotion) {
    const windowEl = stage.querySelector('.window');
    stage.addEventListener('pointermove', (event) => {
      const rect = stage.getBoundingClientRect();
      const x = (event.clientX - rect.left) / rect.width - 0.5;
      const y = (event.clientY - rect.top) / rect.height - 0.5;
      windowEl.style.transform =
        `rotateY(${(-7 + x * 4).toFixed(2)}deg) rotateX(${(2.5 - y * 3).toFixed(2)}deg)`;
    });
    stage.addEventListener('pointerleave', () => {
      windowEl.style.transform = '';
    });
  }
})();
