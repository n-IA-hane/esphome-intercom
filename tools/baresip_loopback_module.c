/* Test-host adapter for Baresip's public network configuration API.
 *
 * The test suite explicitly binds every SIP/RTP peer to 127.0.0.1. Some
 * restricted hosts allow those sockets but do not expose interface discovery.
 * Register only that configured, known address; no interface enumeration,
 * route changes, protocol substitution, or expanded network access is used.
 * Load before the account module with: baresip -m test_loopback.so ...
 */
#include <string.h>
#include <re.h>
#include <baresip.h>


static int module_init(void)
{
    struct config *cfg = conf_config();
    struct network *net = baresip_network();
    struct sa address, listen;
    int err;

    if (!cfg || !net || strcmp(cfg->net.ifname, "127.0.0.1"))
        return EINVAL;

    err = sa_set_str(&address, "127.0.0.1", 0);
    if (err)
        return err;
    err = sa_decode(&listen, cfg->sip.local, str_len(cfg->sip.local));
    if (err || !sa_cmp(&listen, &address, SA_ADDR))
        return EINVAL;

    if (net_is_laddr(net, &address))
        return 0;

    err = net_add_address_ifname(net, &address, "lo");
    if (!err)
        err = uag_reset_transp(false, false);
    if (!err)
        info("test_loopback: configured 127.0.0.1 using native SIP transports\n");
    return err;
}


EXPORT_SYM const struct mod_export DECL_EXPORTS(test_loopback) = {
    "test_loopback",
    NULL,
    module_init,
    NULL
};
