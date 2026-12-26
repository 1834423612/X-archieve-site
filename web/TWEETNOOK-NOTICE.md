# TweetNook interface attribution

The archive reader adapts [TweetNook v1.6.0](https://github.com/GezerWezer/TweetNook/tree/01b5ba66d905bcc27b86f35af30bb730f1b7a7bb), by GezerWezer and TweetNook contributors. Source revision `01b5ba66d905bcc27b86f35af30bb730f1b7a7bb`. The upstream code is licensed under the [Apache License, Version 2.0](public/licenses/TweetNook-2.0.txt).

Adapted upstream sources in `tweetnook/web/` include `index.html`, `fragments/header.html`, `fragments/feed.html`, `fragments/post-views.html`, `fragments/profile-card.html`, `static/js/feed/render/cards.js`, `static/js/themes.js`, and `static/css/{header,controls,feed,styles}.css`. The current archive-box favicon and navigation mark were created for this project.

The adaptation translates the archive controls into Chinese and uses React and Tailwind CSS for the reader. The current three-column navigation, collection queue, responsive layout and media viewer include further project-specific changes. It connects to this project's local PostgreSQL archive and uses its supported collections, search filters, capture jobs and media lifecycle operations. It uses system fonts and offline Iconify controls. Upstream demo records, media, fonts and collection services are not part of the application.
