import glob
import json
import logging
import os
import re
import string
import threading
import time
import xml.etree.ElementTree as ET
from yaml import load
try:
    from yaml import CLoader as Loader
except ImportError:
    from yaml import Loader

from avocado.core import exceptions
from avocado.utils import process
from aexpect.exceptions import ShellError

from provider.v2v import utils_v2v
from virttest import virsh
from virttest import utils_misc
from virttest import xml_utils

LOG = logging.getLogger('avocado.v2v.' + __name__)

RETRY_TIMES = 10


def detect_source_efi(source_xml):
    """
    Detect UEFI and secure boot from source VM libvirt XML.

    :return: (is_uefi, is_secure_boot) or (None, None) on parse error
    """
    try:
        root = ET.fromstring(source_xml)
    except ET.ParseError:
        LOG.warning("Failed to parse source VM XML for EFI detection")
        return None, None

    is_uefi = (root.find("./os[@firmware='efi']") is not None or
               root.find("./os/loader[@type='pflash']") is not None)

    is_secure = (root.find("./features/smm[@state='on']") is not None or
                 root.find("./os/loader[@secure='yes']") is not None or
                 root.find("./os/firmware/feature[@name='secure-boot']"
                           "[@enabled='yes']") is not None)

    return is_uefi, is_secure


class _RebootWatcher(object):
    """Watch for libvirt domain reboot events via 'virsh event'."""

    def __init__(self, vm_name):
        self.vm_name = vm_name
        self.reboot_count = 0
        self._proc = None
        self._thread = threading.Thread(
            target=self._watch, name='reboot-watcher', daemon=True)
        self._thread.start()

    def _watch(self):
        import subprocess
        cmd = ['virsh', 'event', '--domain', self.vm_name,
               '--event', 'reboot', '--loop']
        LOG.info("Starting reboot watcher: %s", ' '.join(cmd))
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            last_reboot_time = time.monotonic()
            for line in self._proc.stdout:
                line = line.decode('utf-8', errors='replace').strip()
                if line:
                    now = time.monotonic()
                    elapsed = now - last_reboot_time
                    since = ('previous reboot' if self.reboot_count
                             else 'watcher started')
                    self.reboot_count += 1
                    LOG.info("Guest reboot detected (#%d), %.1f seconds since %s: %s",
                             self.reboot_count, elapsed, since, line)
                    last_reboot_time = now
        except Exception as e:
            LOG.debug("Reboot watcher ended: %s", e)

    def stop(self):
        if self._proc:
            try:
                self._proc.kill()
                self._proc.wait(timeout=5)
            except Exception:
                pass
        self._thread.join(timeout=5)
        if self.reboot_count:
            LOG.info("Reboot watcher saw %d reboot(s) total",
                     self.reboot_count)


class VMChecker(object):

    """
    Check VM after virt-v2v converted
    """

    def __init__(self, test, params, env):
        utils_v2v.prime_rpm_cache(['virt-v2v'])
        self.errors = []
        self.params = params
        self.vmxml = ''
        self.xmltree = None
        self.vm_name = params.get('main_vm')
        self.v2v_cmd = params.get('v2v_command', '')
        self.original_vm_name = params.get('original_vm_name')
        self.hypervisor = params.get("hypervisor")
        self.target = params.get('target')
        self.input_mode = params.get('input_mode')
        self.output_method = params.get('output_method')
        # Default to q35+bios; explicit values also support i440fx+bios (0),
        # q35+uefi (2), and q35+secure_uefi (3).
        self.boottype = int(params.get("boottype", 1))

        self.os_type = params.get('os_type')
        self.os_version = params.get('os_version', '')
        self.original_vmxml = params.get('original_vmxml')

        if not params.get("boottype") and self.original_vmxml:
            self._detect_boottype_from_source()
        self.vmx_nfs_src = params.get('vmx_nfs_src')
        self.virsh_session = params.get('virsh_session')
        self.virsh_session_id = self.virsh_session.get_id(
            ) if self.virsh_session else params.get('virsh_session_id')
        self.checker = utils_v2v.VMCheck(test, params, env)
        # Should delete the guest when setup_session failed
        try:
            self.setup_session()
        except Exception:
            self.checker.cleanup()
            raise
        if not self.checker.virsh_session_id:
            self.checker.virsh_session_id = self.virsh_session_id
        self.init_vmxml(raise_exception=False)
        # Save NFS mount records like {0:(src, dst, fstype)}
        self.mount_records = {}
        self._reboot_watcher = _RebootWatcher(self.vm_name)

    def cleanup(self):
        self._reboot_watcher.stop()
        self.close_virsh_session()
        try:
            self.checker.cleanup()
        except Exception as e:
            LOG.debug("Exception during cleanup:\n%s", e)
            pass

        if len(self.mount_records) != 0:
            for src, dst, fstype in self.mount_records.values():
                utils_misc.umount(src, dst, fstype)

    def close_virsh_session(self):
        LOG.debug('virsh session %s is closing', self.virsh_session)
        if not self.virsh_session:
            return
        self.virsh_session.close_session()

    def setup_session(self):
        if self.virsh_session and self.virsh_session_id:
            LOG.debug(
                'virsh session %s has already been set',
                self.virsh_session)
            return

        for index in range(RETRY_TIMES):
            LOG.info('Trying %d times', index + 1)
            try:
                self.virsh_session = virsh.VirshPersistent(auto_close=True)
                self.virsh_session_id = self.virsh_session.session_id
            except Exception as detail:
                LOG.error(detail)
            else:
                break

        LOG.debug('new virsh session %s is created', self.virsh_session)
        if not self.virsh_session_id:
            raise exceptions.TestError('Fail to create virsh session')

    def log_err(self, msg):
        LOG.error(msg)
        self.errors.append(msg)

    def init_vmxml(self, raise_exception=True):
        """
        Initialize the self.vmxml.

        The self.vmxml could be empty until VMChecker.run begins.
        It's not necessary to get the xml if you don't need to check it or the
        env is not ready to get the xml.

        e.g. When the VM is in a rhv host, the dumpxml will not success unless
        the VM is started. But the VM may fail to start because of unexpected
        reason, so we should not assume the dumpxml always returns success in
        vmchecker.__init__ function.

        But the self.vmxml must not be empty when vmchecker.run begins.

        :param raise_exception: True to raise exception, False to ignore it.
        """
        if self.vmxml:
            return

        try:
            res = virsh.dumpxml(
                self.vm_name,
                session_id=self.virsh_session_id,
                debug=True)
            if res.exit_status == 0:
                self.vmxml = res.stdout_text.strip()
                self.xmltree = xml_utils.XMLTreeFile(self.vmxml)
        except Exception as e:
            if raise_exception:
                raise
            LOG.debug('Failed to dumpxml: %s', str(e))

    @staticmethod
    def prepare_cpu(vm_name, params):
        """Adjust the converted guest's CPU before the validation boot."""
        # Windows can fail to boot with host-model on some AMD hosts.
        # https://redhat.atlassian.net/browse/RHEL-299124
        if params.get('os_type') != 'windows':
            return

        result = virsh.dumpxml(vm_name, extra='--inactive', ignore_status=False)
        xml = xml_utils.XMLTreeFile(result.stdout_text.strip())
        cpu = xml.find('cpu')
        if cpu is not None and cpu.get('mode') == 'host-model':
            LOG.info('Switching %s from host-model to host-passthrough', vm_name)
            cpu.set('mode', 'host-passthrough')
            xml.write()
            virsh.define(xml.name, ignore_status=False)

    def run(self):
        self.init_vmxml()
        if not self.os_version:
            detected = self._detect_os_version_from_xml()
            if detected:
                self.os_version = detected
        self.check_metadata_libosinfo()
        self.check_genid()
        if self.os_type == 'linux':
            self.check_linux_vm()
        elif self.os_type == 'windows':
            self.check_windows_vm()
        else:
            LOG.warn("Unsupported os type: %s", self.os_type)
        return self.errors

    def check_metadata_libosinfo(self):
        """
        Check if metadata libosinfo attributes value in vm xml match with given param.

        Note: This is not a mandatory checking, if you need to check it, you have to
        set related parameters correctly.
        """
        def _guess_long_id(short_id):
            """
            If libosinfo doesn't have the short_id of an OS, we have to
            guess the final long_id based on the short_id.

            This usually happens when v2v server is on a lower rhel version,
            but the guest has a higher rhel version. On which the libosinfo
            doesn't include the guest info.
            """

            # 'winnt' must precede 'win'
            # 'rhel-atomic' must precede 'rhel'
            os_list = [
                'rhel-atomic',
                'rhel',
                'sles',
                'centos',
                'opensuse',
                'debian',
                'ubuntu',
                'fedora',
                'winnt',
                'win']
            long_id = ''

            for os_i in os_list:
                ptn = r'(%s)(\S+)' % os_i
                res = re.search(ptn, short_id)
                if not res:
                    continue
                os_name, os_ver = res.group(1), res.group(2).lstrip('-')

                if os_name == 'rhel':
                    long_id = 'http://redhat.com/%s/%s' % (os_name, os_ver)
                elif os_name == 'sles':
                    long_id = 'http://suse.com/%s/%s' % (
                        os_name, os_ver.replace('sp', '.'))
                elif os_name == 'centos':
                    long_id = 'http://centos.org/%s/%s' % (os_name, os_ver)
                elif os_name == 'opensuse':
                    long_id = 'http://opensuse.org/%s/%s' % (os_name, os_ver)
                elif os_name == 'debian':
                    long_id = 'http://debian.org/%s/%s' % (os_name, os_ver)
                elif os_name == 'ubuntu':
                    long_id = 'http://ubuntu.com/%s/%s' % (os_name, os_ver)
                elif os_name == 'fedora':
                    long_id = 'http://fedoraproject.org/%s/%s' % (
                        os_name, os_ver)
                elif os_name in ['winnt', 'win']:
                    long_id = 'http://microsoft.com/%s/%s' % (os_name, os_ver)
                else:
                    LOG.debug("Guess long id failed")

                break

            if not long_id:
                raise exceptions.TestError(
                    'Cannot guess long id for %s' % short_id)

            return long_id

        def _id_short_to_long(short_id):
            """
            Convert short_id to long_id
            """
            cmd = 'osinfo-query os --fields=short-id | tail -n +3'
            # Too much debug output if verbose is True
            output = process.run(
                cmd,
                timeout=20,
                shell=True,
                ignore_status=True,
                verbose=False)
            short_id_all = output.stdout_text.splitlines()
            if short_id not in [os_id.strip() for os_id in short_id_all]:
                LOG.info("Not found short_id '%s' on host", short_id)
                long_id = _guess_long_id(short_id)
            else:
                cmd = "osinfo-query os --fields=id short-id='%s'| tail -n +3" % short_id
                output = process.run(
                    cmd,
                    timeout=20,
                    verbose=True,
                    shell=True,
                    ignore_status=True)
                long_id = output.stdout_text.strip()

            return long_id

        LOG.info("Checking metadata libosinfo")
        # 'expect_os_short_id' must be set for libosinfo checking, you can
        # query it by 'osinfo-query os'
        short_id = self.params.get('expect_os_short_id')
        if not short_id:
            reason = 'short_id is not set'
            LOG.info(
                'Skip Checking metadata libosinfo parameters: %s' %
                reason)
            return

        # Need target or output_mode be set explicitly
        if not self.params.get(
                'target') and not self.params.get('output_mode'):
            reason = 'Both target and output_mode are not set'
            LOG.info(
                'Skip Checking metadata libosinfo parameters: %s' %
                reason)
            return

        supported_output = ['libvirt', 'local']
        # Skip checking if any of them is not in supported list
        if self.params.get('target') not in supported_output or self.params.get(
                'output_mode') not in supported_output:
            reason = 'target or output_mode is not in %s' % supported_output
            LOG.info(
                'Skip Checking metadata libosinfo parameters: %s' %
                reason)
            return

        long_id = _id_short_to_long(short_id)

        # '<libosinfo:os id' was changed to '<ns0:os id' after calling
        # vm_xml.VMXML.new_from_inactive_dumpxml.
        # It's probably a problem in vm_xml.
        # <TODO>  Fix it
        #libosinfo_pattern = r'<libosinfo:os id="%s"/>' % long_id
        # A temp workaround for above problem
        libosinfo_pattern = r'<.*?:os id="%s"/>' % long_id
        LOG.info('libosinfo pattern: %s' % libosinfo_pattern)

        if not re.search(libosinfo_pattern, self.vmxml):
            self.log_err('Not find metadata libosinfo')

    def get_device_id_by_name(self, devname):
        """
        Return device id by device name
        :param devname: a device's name provided by RedHat
        """
        # All pci device which provided by Red Hat, Inc.
        # https://devicehunt.com/view/type/pci/vendor/1AF4/
        # https://devicehunt.com/view/type/pci/vendor/1B36
        virtio_name_id_mapping = {
            'Virtio network device': ['1000', '1041'],
            'Virtio block device': ['1001', '1042'],
            'Virtio (memory|1.0) balloon': ['1002', '1045'],
            'Virtio console': ['1003', '1043'],
            'Virtio SCSI': ['1004', '1048'],
            'Virtio RNG': ['1005', '1044'],
            'Virtio filesystem': ['1009', '1049'],
            'Virtio input': ['1052'],
            'Virtio socket': ['1053'],
            'Inter-VM shared memory': ['1110']}

        if devname not in virtio_name_id_mapping.keys():
            LOG.debug('Unknown RedHat virtio device: %s' % devname)
            return []
        return virtio_name_id_mapping[devname]

    def _detect_boottype_from_source(self):
        """
        Auto-detect boottype from source VM XML when not explicitly set.
        """
        is_uefi, is_secure = detect_source_efi(self.original_vmxml)
        if is_uefi is None:
            return
        if not is_uefi:
            LOG.debug("Source VM is BIOS, keeping default boottype=%d",
                      self.boottype)
            return

        self.boottype = 3 if is_secure else 2
        LOG.info("Auto-detected boottype=%d from source VM XML "
                 "(UEFI=%s, secure_boot=%s)", self.boottype, is_uefi,
                 is_secure)

    def _detect_os_version_from_xml(self):
        """
        Auto-detect os_version from libosinfo metadata in converted VM XML.

        :return: os_version string (e.g. 'rhel9.6', 'win2019') or ''
        """
        if not self.vmxml:
            return ''

        match = re.search(r'<[^>]*:os\s+id="(https?://\S+?)"\s*/>', self.vmxml)
        if not match:
            LOG.debug("No libosinfo metadata found in VM XML")
            return ''

        long_id = match.group(1)
        url_patterns = [
            (r'redhat\.com/rhel/(\S+)', 'rhel'),
            (r'suse\.com/sles/(\S+)', 'sles'),
            (r'centos\.org/centos/(\S+)', 'centos'),
            (r'opensuse\.org/opensuse/(\S+)', 'opensuse'),
            (r'debian\.org/debian/(\S+)', 'debian'),
            (r'ubuntu\.com/ubuntu/(\S+)', 'ubuntu'),
            (r'fedoraproject\.org/fedora/(\S+)', 'fedora'),
            (r'microsoft\.com/win(?:nt)?/(\S+)', 'win'),
        ]

        os_ver = ''
        for ptn, prefix in url_patterns:
            m = re.search(ptn, long_id)
            if m:
                os_ver = prefix + m.group(1)
                break

        if not os_ver:
            LOG.warning("Cannot parse os_version from libosinfo id: %s",
                        long_id)
            return ''

        # Normalize Windows server versions: win2k16 -> win2016, etc.
        win_match = re.match(r'^win2k(\d+)(r2)?$', os_ver)
        if win_match:
            num = win_match.group(1)
            suffix = win_match.group(2) or ''
            os_ver = 'win20%s%s' % (num, suffix) if len(num) > 1 \
                else 'win200%s%s' % (num, suffix)

        LOG.info("Auto-detected os_version=%s from libosinfo", os_ver)
        return os_ver

    def get_expected_boottype(self, boottype):
        """
        Return chipset and boottype of the VM.
        :param boottype: a value stands for boottype
        """

        # The value is [chipset, boottype, secure_boot]
        boottype_mapping = {0: ['i440fx', 'bios', False],
                            1: ['q35', 'bios', False],
                            2: ['q35', 'uefi', False],
                            3: ['q35', 'uefi', True]}

        if boottype not in range(4):
            raise exceptions.TestError(
                'Invalid boottype value: %s' %
                str(boottype))

        LOG.debug("expected boot type is %s" % boottype_mapping[boottype])
        return boottype_mapping[boottype]

    def check_vm_boottype(self):
        """
        Check boottype of the guest
        """
        if self.boottype in [
                2, 3] and not self.checker.is_uefi_guest() or self.boottype in [
                0, 1] and self.checker.is_uefi_guest():
            err_msg = "Incorrect boottype of VM"
            self.log_err(err_msg)

    def check_vm_xml(self):
        """
        Checking XML info of the VM.
        """
        LOG.debug('vmxml is:\n%s' % self.vmxml)

        LOG.info("Checking boot os info in VM XML")
        chipset, bootinfo, _ = self.get_expected_boottype(self.boottype)

        chip_pattern = r"machine='pc-%s" % ('q35' if chipset ==
                                            'q35' else 'i440fx')
        if bootinfo == 'uefi':
            boot_pattern = r"type='pflash'"
        else:
            boot_pattern = None

        pattern_list = [chip_pattern, boot_pattern]
        if not all([re.search(pattern_i, self.vmxml)
                    for pattern_i in pattern_list if pattern_i]):
            err_msg = "Checking boot os info failed"
            self.log_err(err_msg)

        root = ET.fromstring(self.vmxml)

        LOG.info("Checking cache='none' not existing in VM XML")
        if self.target == 'libvirt':
            err_msg = "Checking cache='none' not existing failed"
            for disk in root.findall("./devices/disk/driver[@cache]"):
                if disk.get('cache') == 'none':
                    self.log_err(err_msg)

        LOG.info("Checking model='virtio-transitional' not existing in VM XML")
        if self.os_type == 'windows' and self.target == 'libvirt':
            err_msg = "Checking model='virtio-transitional' not existing failed"
            if root.findall(
                    ".//*[@model='virtio-transitional']") or root.findall(".//*[@type='virtio-transitional']"):
                self.log_err(err_msg)

        if self.vsock_check_enabled() and self.is_vsock_supported():
            self.check_xml('./devices/vsock')

    def check_xml(self, xpath, existence=True):
        """
        Checking XML info by XPath
        :param xpath: the XPath of the destination device or attribute.
        :param existence: By default, it checks the existence of the XPath,
            if False, it checks the non-existence of the XPath.
        """
        root = ET.fromstring(self.vmxml)
        LOG.info("Checking %s configuration in VM XML", xpath)
        if existence and not root.findall(xpath):
            err_msg = "Not found %s" % xpath
            self.log_err(err_msg)
        if not existence and root.findall(xpath):
            err_msg = "Found %s unexpectedly" % xpath
            self.log_err(err_msg)

    def check_linux_vm(self):
        """
        Check linux VM after v2v convert.
        Only for RHEL VMs(RHEL4 or later)
        """
        self.checker.create_session()
        # Check OS vendor and distribution
        LOG.info("Checking VM os info")
        os_info = self.checker.get_vm_os_info()
        os_vendor = self.checker.get_vm_os_vendor()
        LOG.info("OS: %s", (os_info))
        if os_vendor not in ['Red Hat', 'SUSE', 'Ubuntu', 'Debian']:
            LOG.warn("Skip %s VM check" % os_vendor)
            return

        # Check OS kernel
        LOG.info("Checking VM kernel")
        kernel_version = self.checker.get_vm_kernel()
        LOG.info("Kernel: %s", kernel_version)
        if re.search('xen', kernel_version, re.IGNORECASE):
            err_msg = "xen kernel still exist after convert"
            self.log_err(err_msg)

        # Check virtio module
        LOG.info("Checking virtio kernel modules")
        modules = self.checker.get_vm_modules()
        if not re.search("virtio", modules):
            err_msg = "Not find virtio module"
            self.log_err(err_msg)

        # Check boottype of the guest
        self.check_vm_boottype()

        # Check virtio PCI devices
        LOG.info("Checking virtio PCI devices")
        pci_devs = self.checker.get_vm_pci_list()
        virtio_devs = ["Virtio network device",
                       "Virtio block device",
                       "Virtio (memory|1.0) balloon"]
        # Virtio RNG supports from kernel-2.6.26 — all test kernels qualify
        virtio_devs.append("Virtio RNG")
        if self.vsock_check_enabled() and self.is_vsock_supported():
            virtio_devs.append("Virtio socket")
        LOG.info("Virtio devices checking list: %s", virtio_devs)
        for dev in virtio_devs:
            dev_pattern = r'Virtio.*%s' % dev.replace('Virtio', '')
            if not re.search(dev_pattern, pci_devs, re.IGNORECASE):
                # Some devices may not be recognized by old guests.
                # Then lspci will display as 'Unclassifed device' with
                # device ID.
                # e.g.
                # Unclassified device [00ff]: Red Hat, Inc Device 1005
                if not any([re.search(dev_id, pci_devs, re.IGNORECASE)
                            for dev_id in self.get_device_id_by_name(dev)]):
                    err_msg = "Not find %s" % dev
                    self.log_err(err_msg)

        # Check virtio disk partition
        LOG.info("Checking virtio disk partition")
        if not self.checker.is_disk_virtio():
            err_msg = "Not found virtio disk"
            self.log_err(err_msg)

        if os_vendor in ['Red Hat', 'SUSE']:
            if not self.checker.is_uefi_guest() and not self.checker.get_grub_device():
                err_msg = "Not find vd? in device.map"
                if self.hypervisor != 'kvm':
                    self.log_err(err_msg)
                else:
                    # Just warning the err if converting from KVM. It may
                    # happen that disk's bus type in xml is not the real bus
                    # type be used when preparing the image. Ex, if the image
                    # is installed with IDE, then you import the image with
                    # bus virtio, the device.map file will be inconsistent with
                    # the xml.
                    # V2V doesn't modify device.map file for this scenario.
                    LOG.warning(err_msg)

        # Check remaining VM XML properties
        self.check_vm_xml()

    def _reconnect_session(self):
        if self.checker.session:
            self.checker.session.close()
            self.checker.session = None
        self.checker.create_session()

    def _check_firstboot_failures(self):
        """
        Check if any firstboot scripts failed and dump the log.

        Firstboot moves scripts to scripts-done after running (unless
        exit code 249 = retry). So remaining .bat files indicate retries
        that never succeeded. Additionally, parse log.txt for non-zero
        exit codes to catch scripts that ran but failed.
        """
        log_path = r'"C:\Program Files\Guestfs\Firstboot\log.txt"'
        try:
            status, log_content = self.checker.run_cmd(
                'type %s' % log_path, debug=False)
        except Exception as e:
            LOG.warning("Could not read firstboot log.txt: %s", e)
            return
        if status != 0:
            LOG.warning("Could not read firstboot log.txt, status=%d", status)
            return

        # CI joins continuation lines, so log each line as a separate record.
        LOG.info("Firstboot log.txt:")
        for line in log_content.splitlines():
            LOG.info("%s", line)

        # Keep this diagnostic non-fatal until its impact is understood.
        if 'The Plug and Play service is not available' in log_content:
            LOG.warning(
                "Firstboot log.txt reports: The Plug and Play service is not available")

        for message in re.findall(
                r'Install failed, retrying in \d+ seconds\.\.\.|'
                r'Install failed after \d+ attempts', log_content):
            LOG.warning("Firstboot QEMU Guest Agent installer: %s", message)

        scripts_dir = r'"C:\Program Files\Guestfs\Firstboot\scripts"'
        try:
            status, output = self.checker.run_cmd('dir /b %s' % scripts_dir)
            if status == 0:
                remaining = [f.strip() for f in output.strip().splitlines()
                             if f.strip() and f.strip().endswith('.bat')]
                if remaining:
                    LOG.warning(
                        "Firstboot scripts stuck (exit 249): %s", remaining)
                else:
                    LOG.info("No stuck scripts in firstboot scripts dir")
        except Exception as e:
            LOG.warning("Could not list firstboot scripts dir: %s", e)

        failed = re.findall(
            r'running "(.*?)".*?exit code (\d+)',
            log_content, re.DOTALL)
        errors = [(script, int(code)) for script, code in failed
                  if int(code) not in (0, 250)]
        if errors:
            for script, code in errors:
                LOG.warning("Firstboot script %s exited with code %d",
                            script, code)
        else:
            LOG.info("All firstboot scripts completed successfully")

    def _perform_windows_checks(self):
        # Check boottype of the guest
        self.check_vm_boottype()

        # Check ballon service is running
        self.checker.firstboot_wait_for(
            lambda: 'running' in self.checker.get_service_info('balloon').lower(),
            "running balloon service", step=30)

        # Check viostor file
        LOG.info("Checking windows viostor info")
        output = self.checker.get_viostor_info()
        if not output:
            err_msg = "Not find viostor info"
            self.log_err(err_msg)

        # Get enumeration drivers
        LOG.info("Getting enumeration drivers")
        output = self.checker.get_enumeration_drivers()
        if re.search('The parameter is incorrect.*', output):
            err_msg = "Can't get all enumeration drivers"
            self.log_err(err_msg)

        # Check Red Hat VirtIO drivers
        LOG.info("Checking VirtIO drivers")
        expected_drivers = ["Red Hat VirtIO SCSI",
                            "Red Hat VirtIO Ethernet Adapte",
                            "VirtIO RNG",
                            "VirtIO Serial",
                            "VirtIO Balloon"]
        win_drivers = self.checker.get_driver_info()
        for driver in expected_drivers:
            if driver in win_drivers:
                LOG.info("Driver %s found", driver)
            else:
                self.log_err("Not find driver: %s" % driver)

        cpu_status = self.checker.get_cpu_status()
        if not re.search(r'OK', cpu_status):
            self.log_err("cpu status is abnormal")

        # Check remaining VM XML properties
        self.check_vm_xml()

    def _wait_for_guest_agent(self):
        """Wait for the guest agent to reply to guest-ping."""
        def agent_ready():
            result = virsh.qemu_agent_command(
                self.vm_name, '{"execute":"guest-ping"}',
                uri=self.virsh_session.get("uri"),
                ignore_status=True, debug=False)
            return (result.exit_status == 0 and
                    'return' in json.loads(result.stdout_text))

        self.checker.firstboot_wait_for(
            agent_ready, "guest-agent reply to guest-ping", step=10)
        LOG.info("Guest-agent replied to guest-ping, continuing")

    def _wait_for_firstboot_complete(self):
        """Wait for the firstboot completion marker through the guest agent."""
        complete_path = r'C:\Program Files\Guestfs\Firstboot\complete'
        command = json.dumps({
            'execute': 'guest-file-open',
            'arguments': {'path': complete_path, 'mode': 'r'}})

        def marker_exists():
            result = virsh.qemu_agent_command(
                self.vm_name, command,
                uri=self.virsh_session.get("uri"),
                ignore_status=True, debug=False)
            if result.exit_status != 0:
                return False
            reply = json.loads(result.stdout_text)
            if 'return' not in reply:
                return False

            # The marker is empty; opening it is enough. Close the returned
            # handle before reporting completion, including handle 0.
            close_cmd = json.dumps({
                'execute': 'guest-file-close',
                'arguments': {'handle': reply['return']}})
            result = virsh.qemu_agent_command(
                self.vm_name, close_cmd,
                uri=self.virsh_session.get("uri"),
                ignore_status=True, debug=False)
            return (result.exit_status == 0 and
                    'return' in json.loads(result.stdout_text))

        self.checker.firstboot_wait_for(
            marker_exists, "firstboot completion marker %s" % complete_path,
            step=10)
        LOG.info("Firstboot completion marker found: %s, continuing",
                 complete_path)

    def check_windows_vm(self):
        """
        Wait for firstboot, then run Windows postboot checks.
        Reconnect and retry shell failures within the firstboot timeout.
        """
        # As of Nov 2026, virt-v2v's firstboot scripts run in this order
        #
        # + Install virtio drivers
        # + Configure networking
        # + Wait for PnP to settle.
        # + Install QEMU guest agent.
        # + Install balloon server.
        # + Uninstall Xen PV, Parallels tools, then VMware Tools.
        # + Bring additional virtio disks online.
        #
        firstboot_complete = False

        while self.checker.remaining_firstboot_timeout():
            error_count = len(self.errors)
            try:
                if utils_v2v.supports_firstboot_sentinel():
                    self._wait_for_firstboot_complete()
                    firstboot_complete = True
                else:
                    self._wait_for_guest_agent()

                # this returns after getting to the network `C:\` prompt.
                # it seems to tolerate windows VMs multiple reboots
                self._reconnect_session()

                if firstboot_complete:
                    self._check_firstboot_failures()

                self._perform_windows_checks()
                return
            except ShellError:
                if firstboot_complete:
                    LOG.info("firstboot completion file found, but we still hit Shell error. raising")
                    raise

                LOG.info("Shell error during Windows validation, reconnecting and retrying",
                         exc_info=True)
                del self.errors[error_count:]
                time.sleep(10)

    def check_genid(self):
        """
        Check genid value in vm xml match with given param.
        """
        def _compose_genid(vm_genid, vm_genidX):
            for index, val in enumerate(
                    map(lambda x: hex(int(x) & ((1 << 64) - 1)), [vm_genid, vm_genidX])):
                # Remove 'L' suffix for python2
                val = val.rstrip('L')
                # if length of val is not equal 18, we must fill the length
                # to 18 with 0.
                if len(val) < 18:
                    zero_pad = 18 - len(val)
                    val = '0x' + '0' * zero_pad + val[2:]
                if index == 0:
                    gen_id = '-'.join([val[n:] if n == -8 else val[n:n + 4]
                                       for n in range(-8, -17, -4)])
                elif index == 1:
                    temp_str = ''.join([val[i:i + 2]
                                        for i in range(0, len(val), 2)][:0:-1])
                    gen_idX = temp_str[:4] + '-' + temp_str[4:]
            return gen_id + '-' + gen_idX

        has_genid = self.params.get('has_genid')
        # Return if not set has_genid
        if not has_genid:
            return

        supported_output = ['libvirt', 'local', 'qemu']
        # Skip checking if any of them is not in supported list
        if self.params.get('output_mode') not in supported_output:
            reason = 'output_mode is not in %s' % supported_output
            LOG.info('Skip Checking genid: %s' % reason)
            return

        LOG.info('Checking genid info in xml')
        LOG.debug('vmxml is:\n%s' % self.vmxml)
        if has_genid == 'yes':
            mount_point = utils_v2v.v2v_mount(self.vmx_nfs_src, 'vmx_nfs_src')
            # For clean up
            self.mount_records[len(self.mount_records)] = (
                self.vmx_nfs_src, mount_point, None)

            cmd = "cat {}/{name}/{name}.vmx".format(
                mount_point, name=self.original_vm_name)
            cmd_result = process.run(cmd, timeout=20, ignore_status=True)
            cmd_result.stdout = cmd_result.stdout_text
            genid_pattern = r'vm.genid = "(-?\d+)"'
            genidX_pattern = r'vm.genidX = "(-?\d+)"'

            genid_list = [
                re.search(
                    i, cmd_result.stdout).group(1) if re.search(
                    i, cmd_result.stdout) else None for i in [
                    genid_pattern, genidX_pattern]]
            if not all(genid_list):
                LOG.info(
                    'vm.genid or vm.genidX is missing:%s' %
                    genid_list)
                # genid will not be in vmxml
                if re.search(r'genid', self.vmxml):
                    self.log_err('Unexpected genid in xml')
                return

            genid_str = _compose_genid(*genid_list)
            LOG.debug('genid string is %s' % genid_str)

            if not re.search(genid_str, self.vmxml):
                self.log_err('Not find genid or genid is incorrect')
        elif has_genid == 'no':
            if re.search(r'genid', self.vmxml):
                self.log_err('Unexpected genid in xml')

    def vsock_check_enabled(self):
        """
        Check if vsock should be checked for VM.
        """
        return self.params.get('enable_vsock_check', 'no') == 'yes'

    def is_vsock_supported(self):
        """
        Check if vsock is supported for the guest OS version.
        """
        vsock_skiplist = ['rhel6.10', 'opensuse42.\d+', 'rhel5.11']
        if not self.os_version or self.os_type != 'linux':
            return False
        for i in vsock_skiplist:
            if re.match(i, self.os_version):
                return False
        return self.target == 'libvirt'


def check_local_output(params):
    """
    Check -o local result

    Only do basic checking, '-o libvirt' already does
    the whole checking process.
    """
    LOG.info('checking local output')

    os_directory = params.get('os_directory')
    disk_count = int(params.get('vm_disk_count', 0))
    vm_name = params.get('main_vm')

    result = True
    # Checking all disks
    for i, c in enumerate(string.ascii_lowercase):
        if i == disk_count:
            break
        disk_file_name = "%s-%s" % (vm_name, 'sd%s' % c)
        disk_file = os.path.join(os_directory, disk_file_name)
        if not os.path.exists(disk_file):
            LOG.error('Not found %s' % disk_file)
            result = False

    # Check xml file
    xml_file = os.path.join(os_directory, '%s.xml' % vm_name)
    if not os.path.exists(xml_file):
        LOG.error('Not found %s' % xml_file)
        result = False
    else:
        # Check 'cache_none' in xml file
        LOG.info("Checking cache='none' not exist in %s" % xml_file)
        root = ET.parse(xml_file).getroot()
        for disk in root.findall("./devices/disk/driver[@cache]"):
            if disk.get('cache') == 'none':
                result = False
                break

    return result


def check_qemu_output(params):
    """
    Check -o qemu result

    Only do basic checking, '-o libvirt' already does
    the whole checking process.
    """
    LOG.info('checking -o qemu output')

    os_directory = params.get('os_directory')
    vm_name = params.get('main_vm')

    result = True
    # Check sh file
    sh_file = os.path.join(os_directory, '%s.sh' % vm_name)
    if not os.path.exists(sh_file):
        LOG.error('Not found %s' % sh_file)
        result = False
    else:
        LOG.info("Stating the guest by %s" % sh_file)
        cmd = 'timeout -s 9 30s %s' % sh_file
        cmd_result = process.run(cmd, shell=True, ignore_status=True)
        output = cmd_result.stdout_text.strip() + cmd_result.stderr_text.strip()
        if 'server running' not in output or 'warning' in output:
            result = False

    return result


def check_kubevirt_output(params):
    """
    Check -o kubevirt result
    """
    LOG.info('checking kubevirt output')

    os_directory = params.get('os_directory')
    disk_count = int(params.get('vm_disk_count', 0))

    result = True

    with open(glob.glob("%s/*.yaml" % os_directory)[0])as fd:
        LOG.debug(fd.read())
        fd.seek(0)
        data = load(fd, Loader=Loader)

    if disk_count != len(data['spec']['template']['spec']['domain']['devices']['disks']):
        LOG.debug('expect disk count: %s' % disk_count)
        result = False

    return result
