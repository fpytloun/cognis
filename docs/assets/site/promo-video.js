document.addEventListener("click", (event) => {
  const poster = event.target.closest(".promo-video__play");
  if (!poster || event.defaultPrevented || event.button !== 0 ||
      event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;

  event.preventDefault();
  const player = document.createElement("iframe");
  player.title = "Cognis overview video";
  player.src = "https://www.youtube-nocookie.com/embed/fjPwNEow7h4?autoplay=1";
  player.allow = "autoplay; encrypted-media; picture-in-picture";
  player.allowFullscreen = true;
  player.referrerPolicy = "strict-origin-when-cross-origin";
  poster.replaceWith(player);
  player.focus();
});
