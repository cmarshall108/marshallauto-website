(function () {
    'use strict';

    function httpsUrl(value) {
        if (typeof value !== 'string' || !value) return null;
        try {
            const url = new URL(value);
            if (url.protocol === 'https:' && !url.username && !url.password && !url.port) return url;
        } catch (error) {
            return null;
        }
        return null;
    }

    function googleMapsUrl(value) {
        const url = httpsUrl(value);
        if (!url) return null;
        const host = url.hostname;
        if (host === 'google.com' || host.endsWith('.google.com') || host === 'maps.app.goo.gl'
            || (host === 'goo.gl' && url.pathname.startsWith('/maps/'))) return url;
        return null;
    }

    function externalLink(url, name) {
        const link = document.createElement('a');
        link.href = url.href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = name;
        return link;
    }

    function renderStars(element, rating) {
        element.setAttribute('role', 'img');
        element.setAttribute('aria-label', `${rating} out of 5 stars`);
        for (let index = 0; index < 5; index += 1) {
            const icon = document.createElement('i');
            icon.className = index < Math.floor(rating) ? 'bi bi-star-fill' : 'bi bi-star text-black-50';
            icon.setAttribute('aria-hidden', 'true');
            element.append(icon);
        }
    }

    function reviewCard(template, review, compact) {
        if (!review || typeof review.author !== 'string' || !review.author.trim()
            || typeof review.text !== 'string' || !review.text.trim()
            || !Number.isInteger(review.rating) || review.rating < 1 || review.rating > 5) return null;
        const source = googleMapsUrl(review.url);
        if (!source) return null;

        const card = template.content.cloneNode(true);
        card.querySelector('[data-google-review-text]').textContent = `“${review.text}”`;
        card.querySelector('[data-google-review-source]').href = source.href;

        const author = card.querySelector('[data-google-review-author]');
        const profile = googleMapsUrl(review.author_url);
        if (profile) author.append(externalLink(profile, review.author));
        else author.textContent = review.author;

        const photo = httpsUrl(review.author_photo_url);
        if (photo && photo.hostname.endsWith('.googleusercontent.com')) {
            const avatar = card.querySelector('[data-google-review-photo]');
            avatar.src = photo.href;
            avatar.hidden = false;
        }

        const rating = card.querySelector('[data-google-review-rating]');
        if (compact) rating.textContent = ` · ${review.rating}/5`;
        else renderStars(rating, review.rating);

        if (typeof review.relative_time === 'string' && review.relative_time.trim()) {
            card.querySelector('[data-google-review-time]').textContent = ` · ${review.relative_time}`;
        }
        return card;
    }

    function renderSummary(element, payload, compact, hasRating, hasCount) {
        const contents = document.createDocumentFragment();
        if (hasRating) {
            const rating = document.createElement('strong');
            rating.textContent = payload.rating.toFixed(1);
            contents.append(rating, compact ? '/5 on Google' : ' out of 5 on Google');
        }
        if (hasCount) {
            const label = payload.count === 1 ? 'review' : 'reviews';
            const count = payload.count.toLocaleString('en-US');
            contents.append(hasRating ? ` · ${count} ${label}` : `${count} Google ${label}`);
        }
        element.replaceChildren(contents);
        element.hidden = false;
    }

    function renderReviews(section, payload) {
        if (!payload || !Array.isArray(payload.reviews)) return;
        const template = section.querySelector('[data-google-review-template]');
        const list = section.querySelector('[data-google-review-list]');
        const summary = section.querySelector('[data-google-review-summary]');
        const credit = section.querySelector('[data-google-review-credit]');
        const compact = section.hasAttribute('data-google-review-compact');
        const limit = Number(section.dataset.googleReviewLimit);
        const cards = document.createDocumentFragment();

        for (const review of payload.reviews) {
            if (cards.childElementCount >= limit) break;
            const card = reviewCard(template, review, compact);
            if (card) cards.append(card);
        }
        const hasReviews = cards.childElementCount > 0;
        const hasRating = Number.isFinite(payload.rating) && payload.rating >= 1 && payload.rating <= 5;
        const hasCount = Number.isInteger(payload.count) && payload.count >= 0;
        if (!hasReviews && !hasRating && !hasCount) return;

        if (hasRating || hasCount) renderSummary(summary, payload, compact, hasRating, hasCount);
        else summary.hidden = true;
        list.replaceChildren(cards);
        credit.querySelector('[data-google-review-order]').hidden = !hasReviews;
        const attributionList = credit.querySelector('[data-google-review-attributions]');
        for (const attribution of Array.isArray(payload.attributions) ? payload.attributions : []) {
            if (!attribution || typeof attribution.name !== 'string' || !attribution.name.trim()) continue;
            const link = httpsUrl(attribution.url);
            attributionList.append(' · ', link ? externalLink(link, attribution.name) : attribution.name);
        }
        credit.hidden = false;
    }

    async function loadReviews(section) {
        try {
            const endpoint = new URL(section.dataset.googleReviewsUrl, window.location.origin);
            if (endpoint.origin !== window.location.origin) return;
            const response = await fetch(endpoint, { credentials: 'omit', cache: 'no-store' });
            if (response.ok) renderReviews(section, await response.json());
        } catch (error) {
            // Keep the existing review section when the live source is unavailable.
        }
    }

    document.querySelectorAll('[data-google-reviews-url]').forEach(function (section) {
        if (!('IntersectionObserver' in window)) {
            loadReviews(section);
            return;
        }
        const observer = new IntersectionObserver(function (entries) {
            if (!entries.some(function (entry) { return entry.isIntersecting; })) return;
            observer.disconnect();
            loadReviews(section);
        });
        observer.observe(section);
    });
})();
