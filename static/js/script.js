document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('[data-confirm]').forEach((el) => {
    el.addEventListener('click', (e) => {
      if (!window.confirm(el.getAttribute('data-confirm'))) e.preventDefault();
    });
  });

  const toggle = document.querySelector('.toggle-password');
  const password = document.querySelector('#password');
  if (toggle && password) {
    toggle.addEventListener('click', () => {
      const visible = password.type === 'text';
      password.type = visible ? 'password' : 'text';
      toggle.textContent = visible ? 'Show' : 'Hide';
      toggle.setAttribute('aria-label', visible ? 'Show password' : 'Hide password');
    });
  }

  document.querySelectorAll('.flash').forEach((message) => {
    window.setTimeout(() => {
      message.style.transition = 'opacity .35s ease, transform .35s ease';
      message.style.opacity = '0';
      message.style.transform = 'translateY(-4px)';
      window.setTimeout(() => message.remove(), 380);
    }, 5000);
  });
});
