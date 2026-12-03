.. _playwright:

##################
Browser.Playwright
##################


New Playwright based browser automation library. Upstream examples,
docs and issue tracker available at `github.`_

.. _github.: https://github.com/marketsquare/robotframework-browser#robotframework-browser

Install instructions
====================

The Playwright based browser library uses bundled browser executables as part of its package to avoid
browser version conflicts and to enable browser patches to maximize automation possibilities. In practice
this means that some extra steps are required to install it for use in a project.

conda.yaml
------------------------------------------------------
Ensure you're using python 3.7 or newer.

Add ``nodejs``, ``robotframework-browser`` and ``rccPostInstall: rfbrowser init`` to ``conda.yaml``.

Example ``conda.yaml``:

.. code-block:: yaml

  channels:
    - conda-forge

  dependencies:
    - python=3.9.13
    - pip=22.1.2
    - nodejs=16.14.2
    - pip:
      - robotframework-browser==14.1.0
      - rpaframework==17.0.1
  rccPostInstall:
    - rfbrowser init

pip
---
See `upstream installation instructions`_

.. _upstream installation instructions: https://github.com/MarketSquare/robotframework-browser#installation-instructions

Connect to an existing Chromium browser
=======================================

To connect to a remote browser without installing browsers on the machine
running the task, initialize the Browser library with
``rfbrowser init --skip-browsers``. This still installs the Node dependencies.

Set ``CDP_URL`` to the browser-level WebSocket URL of a running Chromium
browser. Use the full URL from your provider, including its path and any query
parameters. The `Cloudbrowser connection guide <https://cloudbrowser.tv/docs/connections>`_
shows one way to get an authenticated endpoint. Treat that URL as a credential
and keep it out of source control and shared logs.

The task below attaches to a browser with an open tab titled *Example Domain*.
It selects the first existing tab and checks its title without navigating.

.. code-block:: robotframework

    *** Settings ***
    Library    RPA.Browser.Playwright    auto_closing_level=MANUAL

    *** Tasks ***
    Inspect an existing tab
        ${browser}=    Connect To Browser    %{CDP_URL}    use_cdp=${TRUE}
        ${pages}=    Get Page Ids    browser=${browser}
        Should Not Be Empty    ${pages}
        Switch Page    ${pages}[0]
        Get Title    ==    Example Domain

``auto_closing_level=MANUAL`` disables automatic page and context cleanup.
The task can finish while the tabs remain available to another client. Use
your browser provider's controls to stop the browser when you are finished.

Keywords
========

🔗 Direct link to `keyword documentation <../../libdoc/RPA_Browser_Playwright.html>`_.

--------

.. raw:: html

   <iframe scrolling="no" id="libdoc" src="../../libdoc/RPA_Browser_Playwright.html"></iframe>
