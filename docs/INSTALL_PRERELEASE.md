# Install a prerelease

Home Assistant 2026.11 moved HACS into **Settings > Marketplace**. The
Marketplace offers stable releases by default. To try a fix from the
development branch, enable prereleases for **VoIP Stack**. The screenshots
show an update from v2026.12.2 to v2027.1.0-dev. Check the version and
requirements on the release you choose.

**Make a backup before you start.** Open **Settings > System > Backups** and
include the Home Assistant settings. You need it if you want to
[go back to the stable release](#go-back-to-the-stable-release).

1. Sign in as an administrator and open **Settings > Marketplace**. On your
   first visit, read the notice, check **I understand the risks and agree** if
   you accept it and select **Continue**.

   ![Marketplace in Home Assistant Settings](images/marketplace/settings.png)

   <details>
   <summary>First visit to the Marketplace</summary>

   ![First-visit community content notice with Continue](images/marketplace/first-visit.png)

   </details>

2. Choose **Browse**, search for **VoIP Stack** and open the result by **n-IA-hane**.

   ![Marketplace search result for VoIP Stack by n-IA-hane](images/marketplace/browse.png)

3. Open the three-dot menu in the upper-right corner of the **VoIP Stack**
   page and select **Include pre-releases**.

   ![VoIP Stack repository menu with Include pre-releases](images/marketplace/include-menu.png)

4. Select **Include** to confirm. The repository page now shows
   **Pre-releases included**.

   ![Confirmation dialog with the Include button](images/marketplace/include-confirm.png)

5. If you already have the stable release, select **Update**. Check that
   **Latest version** is the preview you want, then select **Update** in
   the dialog. For a first installation, choose **Install** instead.

   ![VoIP Stack with v2026.12.2 installed and v2027.1.0-dev available](images/marketplace/update.png)

   ![Update dialog with the installed stable version, the development version and its release notes](images/marketplace/update-confirm.png)

6. After an update, select **Restart Home Assistant** on the repository page.
   Choose **Restart Home Assistant** in the restart menu, then **Restart** to
   confirm. When HA is back, check the installed version on the VoIP Stack page
   and reload any open dashboard that uses its cards.

   ![VoIP Stack page asking for a Home Assistant restart](images/marketplace/restart-required.png)

   ![Restart menu with Restart Home Assistant selected](images/marketplace/restart-options.png)

   ![Final restart confirmation](images/marketplace/restart-confirm.png)

   ![Marketplace showing the installed VoIP Stack prerelease](images/marketplace/installed.png)

<details>
<summary>Choose a specific prerelease</summary>

On the **VoIP Stack** page, open the three-dot menu and select **Install
another version**. Open **Version**, choose the entry marked **Pre-release**,
then select **Install** or **Update**. Restart Home Assistant if prompted.

![Repository menu with Install another version](images/marketplace/version-menu.png)

![Version list showing the development release marked Pre-release](images/marketplace/version-list.png)

![Dialog that updates VoIP Stack to the chosen prerelease](images/marketplace/install.png)

</details>

<details>
<summary>Already on the dev version and testing a newer fix?</summary>

The project publishes new builds under the same dev tag, so the installed
version can stay the same after a fix is published. On the
**VoIP Stack** page, open the three-dot menu, select **Reinstall** and confirm
with **Reinstall**. Restart Home Assistant as in step 6.

![Installed VoIP Stack repository menu with Reinstall](images/marketplace/reinstall-menu.png)

![Reinstall confirmation for the currently installed development version](images/marketplace/reinstall.png)

</details>

## Go back to the stable release

Restore the backup you made before installing the prerelease. It brings back
both the stable version and the settings that belong to it.

Installing the older version over the newer settings is not enough. A
prerelease can save options that the stable release does not know. For
example, v2026.12.2 does not start with queue settings saved by v2027.1.0-dev:
the integration page shows **Correct the saved duration policy through
Repairs**. If you see this message after going back, restore the backup or
install the prerelease again.
