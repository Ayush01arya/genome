/* Demo video page: the chapter buttons seek the video, and the chapter being watched is marked. */
(() => {
  const video = document.getElementById('demo-video');
  const chapters = [...document.querySelectorAll('#chapters [data-t]')];
  if (!video || !chapters.length) return;

  for (const button of chapters) {
    button.addEventListener('click', () => {
      video.currentTime = Number(button.dataset.t);
      video.play().catch(() => { /* autoplay blocked: the position is still set */ });
    });
  }

  const mark = () => {
    let current = null;
    for (const button of chapters) if (video.currentTime >= Number(button.dataset.t)) current = button;
    for (const button of chapters) {
      const on = button === current && (video.currentTime > 0 || !video.paused);
      button.closest('li').classList.toggle('is-current', on);
      if (on) button.setAttribute('aria-current', 'true'); else button.removeAttribute('aria-current');
    }
  };
  video.addEventListener('timeupdate', mark);
  video.addEventListener('seeked', mark);
})();
