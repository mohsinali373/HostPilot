"""Every licence command the provider documents, grouped by product, for the Commands tab.

Source: docs.license.cheap pages index.php (Installation), troubleshoot.php, phpels.php, ssl.php,
security.php and litespeed.php, read on 2026-11-14. Nothing here is invented: products the docs give no
command for say so instead of showing a guess.
"""
MIRROR = "https://mirror.resellercenter.ir"


def _install(keyword, check):
    return [("Install & activate the licence", "bash <( curl %s/pre.sh ) %s; %s" % (MIRROR, keyword, check)),
            ("Update / refresh the licence", check)]


# (title, product keys for images, note, [(label, command), ...])
GROUPS = [
    ("Before you start", [], "Run every command as root over SSH, not in the WHM terminal.", [
        ("Switch to the root user (keep the hyphen)", "sudo su -"),
        ("Remove another licence system first", "wget -O remover %s/remover; chmod +x remover; ./remover" % MIRROR),
    ]),
    ("cPanel (VPS & Dedicated)", ["cpanel", "cpaneldedicated"], "", _install("cPanel", "RcLicenseCP") + [
        ("Verify at verify.cpanel.net (avoids datacenter abuse reports)", "touch /etc/.verifylicense ; RcLicenseCP"),
        ("Fix error 500 / Invalid License File / other cPanel issues", "RcLicenseCP -fix"),
        ("Fix PostgreSQL login failed", "RcLicenseCP -pgsql"),
        ("Install cPanel locale files", "RcLicenseCP -locale"),
        ("Install FleetSSL with its licence", "RcLicenseCP -fleetssl"),
        ("Install the LetsEncrypt AutoSSL provider", "/usr/local/cpanel/scripts/install_lets_encrypt_autossl_provider"),
        ("Install a valid SSL on the hostname", "/usr/local/cpanel/bin/checkallsslcerts"),
    ]),
    ("cPanel PHP ELS (TuxCare)", ["cpanel", "cpaneldedicated"], "Not supported on Ubuntu servers yet.", [
        ("Enable TuxCare ELS", "RcLicenseCP -tuxcare"),
        ("Choose PHP ELS versions (interactive list)", "RcLicenseCP -php"),
        ("List available PHP versions", "RcLicenseCP -php -list"),
        ("Select every version (alt-php group)", "RcLicenseCP -php -all"),
        ("Install chosen versions directly", "RcLicenseCP -php -versions=7.4,8.0"),
        ("Do not ask for confirmation", "RcLicenseCP -php -yes"),
        ("Print the commands instead of running them", "RcLicenseCP -php -dry-run"),
        ("Force the package manager (dnf or yum)", "RcLicenseCP -php -pm dnf/yum"),
        ("PHP ELS installation in manual mode", "RcLicenseCP -php -manual"),
        ("Help", "RcLicenseCP -php -help"),
    ]),
    ("cPanel security tips", ["cpanel", "cpaneldedicated"], "From the provider's security page.", [
        ("Install the CSF firewall", "cd /usr/src\nrm -fv csf.tgz\nwget https://download.configserver.com/csf.tgz\ntar -xzf csf.tgz\ncd csf\nsh install.sh"),
        ("Test the CSF modules", "perl /usr/local/csf/bin/csftest.pl"),
        ("Restart SSH after changing its port in /etc/ssh/sshd_config", "service sshd restart"),
    ]),
    ("LiteSpeed", ["litespeed"], "", _install("liteSpeed", "RcLicenseLSWS") + [
        ("Check the running core / worker count", "ps aux | grep litespeed"),
    ]),
    ("CloudLinux", ["cloudlinux"], "", _install("CloudLinux", "RcLicenseCLN") + [
        ("Enable TuxCare ELS (part of the CloudLinux licence)", "RcLicenseCLN -tuxcare"),
    ]),
    ("Imunify360", ["imunify360"], "", _install("Imunify360", "RcLicenseImunify360")),
    ("WP Squared", ["wp2"], "", _install("wp2", "RcLicenseWP")),
    ("Softaculous", ["softaculous"], "", _install("Softaculous", "RcLicenseSoftaculous")),
    ("SitePad", ["sitepad"], "", _install("Sitepad", "RcLicenseSitepad")),
    ("Plesk (VPS & Dedicated)", ["plesk"], "", _install("Plesk", "RcLicensePlesk")),
    ("Virtualizor", ["virtualizor"], "", _install("Virtualizor", "RcLicenseVirtualizor")),
    ("JetBackup", ["jetbackup"], "", _install("JetBackup", "RcLicenseJetBackup")),
    ("KernelCare", ["kernelcare"], "", _install("KernelCare", "RcLicenseKernelCare")),
    ("VirtFusion", ["virtfusion"], "", _install("Virtfusion", "RcLicenseVirtfusion")),
    ("Backuply", ["backuply"], "", _install("Backuply", "RcLicenseBackuply")),
    ("Webuzo", ["webuzo"], "", _install("Webuzo", "RcLicenseWebuzo")),
    ("WHMReseller", ["whmreseller"], "", _install("WHMReseller", "RcLicenseWHMReseller")),
    ("WHMSonic", ["whmsonic"], "", _install("WHMSonic", "RcLicenseWHMSonic")),
    ("DirectAdmin", ["directadmin"], "", _install("DirectAdmin", "RcLicenseDA")),
    ("DA Reseller", ["dareseller"], "", _install("DAReseller", "RcLicenseDAReseller")),
    ("OSM (Outgoing Spam Monitor)", ["osm"], "", _install("OSM", "RcLicenseOSM")),
    ("CXS", ["cxs"], "", _install("CXS", "RcLicenseCXS")),
    ("CPGuard", ["cpguard"], "", _install("CPGuard", "RcLicenseCPGuard")),
    ("WHMCS", ["whmcs"], "No shell command: download the licence file and replace "
                         "YOUR-WHMCS-PATH/vendor/whmcs/whmcs-foundation/lib/License.php with it.", [
        ("Licence file (WHMCS before 9.1.0)", "%s/WHMCSLicense.zip?2" % MIRROR),
        ("Licence file (WHMCS 9.1.0 and newer)", "%s/WHMCSLicensev2.zip" % MIRROR),
        ("File to replace", "YOUR-WHMCS-PATH/vendor/whmcs/whmcs-foundation/lib/License.php"),
    ]),
    ("LiteSpeed ADC", ["lslb"], "The provider's documentation has no command for LiteSpeed ADC. Ask support.", []),
]


# docs.license.cheap (index.php, troubleshoot.php, faq.php, cmds.php, read again on 2026-11-21) has no command
# that removes one product's licence. Its only "remover" is for licences of ANOTHER licence system, before
# installing this one. The program files (RcLicenseCP, RcLicenseLSWS) are packed binaries with no listed
# uninstall option. So the page says how a single licence really ends instead of showing a guessed command.
REMOVE_NOTE = ("The provider has no command that removes only this licence. To stop it: press Cancel on the licence "
               "(Licences tab) or cancel it in the reseller panel; it keeps working until its paid-until date and "
               "then stops. Do not run the remover for this: it is for another licence system.")


# extra cPanel lists (not a licence of their own): no removal note there
NOT_A_LICENCE = {"cPanel PHP ELS (TuxCare)", "cPanel security tips"}


def groups(image_of):
    """Groups ready for the page. image_of(product_key) -> image name."""
    out = []
    for title, keys, note, cmds in GROUPS:
        # one logo per list: cPanel VPS and Dedicated are the same brand, two logos looked doubled
        images = [image_of(k) for k in keys if image_of(k)][:1]
        out.append({"title": title, "images": images, "note": note, "remove": REMOVE_NOTE if keys and title not in NOT_A_LICENCE else "",
                    "commands": [{"label": label, "command": cmd} for label, cmd in cmds]})
    return out
