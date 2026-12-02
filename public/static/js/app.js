/* Tree Gigs front-end behaviour. Kept in one external file (no inline scripts)
   so the Content-Security-Policy can block any injected script. */
(function () {
  'use strict';

  // --- Service worker (offline page + faster static files) -------------------
  if ('serviceWorker' in navigator) {
    window.addEventListener('load', function () {
      navigator.serviceWorker.register('/sw.js').catch(function () {});
    });
  }

  // --- "Are you sure?" on forms with data-confirm -----------------------------
  document.querySelectorAll('form[data-confirm]').forEach(function (form) {
    form.addEventListener('submit', function (e) {
      if (!window.confirm(form.getAttribute('data-confirm'))) e.preventDefault();
    });
  });

  // --- Shrink photos in the browser before uploading ---------------------------
  // Phone photos are 3-12 MB each; Vercel accepts about 4.5 MB per request. Resizing to
  // 1600px JPEG (~200-500 KB) keeps uploads under that and makes them fast on mobile data.
  var MAX_SIDE = 1600;
  function shrink(file) {
    if (!/^image\//.test(file.type) || !window.createImageBitmap) return Promise.resolve(file);
    return createImageBitmap(file, { imageOrientation: 'from-image' }).then(function (bmp) {
      var scale = Math.min(1, MAX_SIDE / Math.max(bmp.width, bmp.height));
      if (scale === 1 && file.size < 1024 * 1024) return file;  // already small
      var canvas = document.createElement('canvas');
      canvas.width = Math.round(bmp.width * scale);
      canvas.height = Math.round(bmp.height * scale);
      canvas.getContext('2d').drawImage(bmp, 0, 0, canvas.width, canvas.height);
      return new Promise(function (resolve) {
        canvas.toBlob(function (blob) {
          resolve(blob ? new File([blob], file.name.replace(/\.[^.]+$/, '') + '.jpg', { type: 'image/jpeg' }) : file);
        }, 'image/jpeg', 0.85);
      });
    }).catch(function () { return file; });  // unreadable here: let the server decide
  }

  document.querySelectorAll('form[data-resize-images]').forEach(function (form) {
    form.addEventListener('submit', function (e) {
      if (form.dataset.resized === '1' || typeof DataTransfer === 'undefined') return;
      var inputs = Array.prototype.filter.call(form.querySelectorAll('input[type=file]'),
        function (i) { return i.files && i.files.length; });
      if (!inputs.length) return;
      e.preventDefault();
      var buttons = form.querySelectorAll('button');
      buttons.forEach(function (b) { b.disabled = true; });
      Promise.all(inputs.map(function (input) {
        return Promise.all(Array.prototype.map.call(input.files, shrink)).then(function (files) {
          var dt = new DataTransfer();
          files.forEach(function (f) { dt.items.add(f); });
          input.files = dt.files;
        });
      })).then(function () {
        var max = parseInt(form.dataset.maxBytes || '0', 10), total = 0;
        inputs.forEach(function (i) {
          Array.prototype.forEach.call(i.files, function (f) { total += f.size; });
        });
        if (max && total > max * 0.9) {
          buttons.forEach(function (b) { b.disabled = false; });
          alert('Those photos are too large to upload at once. Please pick fewer photos and add the rest after.');
          return;
        }
        form.dataset.resized = '1';
        form.submit();  // plain submit() skips these handlers, so this runs once
      });
    });
  });

  // --- Prevent double-submits (slow mobile connections) -----------------------
  document.querySelectorAll('form[method="post"]').forEach(function (form) {
    form.addEventListener('submit', function (e) {
      if (e.defaultPrevented) return;
      form.querySelectorAll('button').forEach(function (b) {
        setTimeout(function () { b.disabled = true; }, 0);
      });
    });
  });
  // Re-enable buttons if the user comes back with the Back button (page restored from cache).
  window.addEventListener('pageshow', function () {
    document.querySelectorAll('form button').forEach(function (b) { b.disabled = false; });
  });

  function geolocate(onOk) {
    if (!navigator.geolocation) { alert('Location is not supported on this device.'); return; }
    navigator.geolocation.getCurrentPosition(onOk, function (err) {
      alert('Could not get your location: ' + err.message);
    }, { enableHighAccuracy: true, timeout: 10000 });
  }

  // --- GPS auto-fill on the "Post a gig" form ----------------------------------
  var gpsBtn = document.querySelector('[data-gps-fill]');
  if (gpsBtn) {
    gpsBtn.addEventListener('click', function () {
      geolocate(function (pos) {
        document.getElementById('gps_lat').value = pos.coords.latitude.toFixed(6);
        document.getElementById('gps_lng').value = pos.coords.longitude.toFixed(6);
      });
    });
  }

  // --- Map page -----------------------------------------------------------------
  var mapEl = document.getElementById('map');
  if (mapEl && window.L) {
    var center = [parseFloat(mapEl.dataset.lat), parseFloat(mapEl.dataset.lng)];
    var map = L.map(mapEl).setView(center, 11);
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
    }).addTo(map);

    var dataEl = document.getElementById('gigs-data');
    var markers = dataEl ? JSON.parse(dataEl.textContent) : [];
    var bounds = [];
    markers.forEach(function (g) {
      // Build the popup with DOM text nodes: user-written titles can never become HTML.
      var box = document.createElement('div');
      var title = document.createElement('strong');
      title.textContent = g.title;
      box.appendChild(title);
      box.appendChild(document.createElement('br'));
      box.appendChild(document.createTextNode(g.service_type + (g.approx ? ' (approx. area)' : '')));
      box.appendChild(document.createElement('br'));
      var link = document.createElement('a');
      link.href = g.url;
      link.textContent = 'View details';
      box.appendChild(link);
      L.marker([g.lat, g.lng]).addTo(map).bindPopup(box);
      bounds.push([g.lat, g.lng]);
    });
    if (bounds.length > 1) map.fitBounds(bounds, { padding: [30, 30], maxZoom: 13 });
    else if (bounds.length === 1) map.setView(bounds[0], 12);

    var locateBtn = document.querySelector('[data-locate-me]');
    if (locateBtn) {
      locateBtn.addEventListener('click', function () {
        geolocate(function (pos) {
          var here = [pos.coords.latitude, pos.coords.longitude];
          map.setView(here, 13);
          L.circle(here, { radius: 60 }).addTo(map).bindPopup('You are here').openPopup();
        });
      });
    }
  }
})();
