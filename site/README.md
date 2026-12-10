# The subenv website

One static page, `public/index.html`. It deploys with
[project-kit](https://github.com/Heknon/project-kit) from this directory: a pull request that
changes `site/` gets a preview, `dev` deploys to the dev domain and `master` to production.
Changes elsewhere in the repository don't deploy it.

To look at it locally, open `public/index.html` in a browser.
