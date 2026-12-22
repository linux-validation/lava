# Test definitions

The test definition is a `yaml` file that describe the tests that you want LAVA
to run on the DUT.

## Smoke example

Let's look at this example:

```yaml
--8<-- "tests/smoke.yaml"
```

## Metadata

The `metadata` dictionary describes the test. `format` and `name` are mandatory
while `description` is optional.

### dependency_path

LAVA copies the whole test repository to the DUT, but most tests only need a
few files from it. List those files in `dependency_path`. LAVA then keeps them
and the directory of the test definition, and deletes the rest. This removes
`.git` too. Add `/.git` if the test needs it.

```yaml
metadata:
  format: Lava-Test Test Definition 1.0
  name: ltp
  dependency_path:
    - /automated/bin/*/skipgen
    - /automated/lib/*
    - /automated/utils/*
```

Each entry is a glob from the repository root, and the leading `/` is optional.
If an entry matches a directory, LAVA keeps the whole directory. `*` does not
match files that start with a `.`. When a kept file is a symlink, LAVA keeps
its target too, if the target is in the repository.

The job fails if an entry matches nothing or points outside the repository.

Without `dependency_path`, LAVA copies everything. With an empty list, LAVA
keeps only the directory of the test definition. If the test definition is in
the repository root, that is the whole repository, so nothing is removed.

It works for [git](../../technical-references/job-definition/actions/test.md#git)
and [url](../../technical-references/job-definition/actions/test.md#url)
repositories. Submodules cloned with
[recursive](../../technical-references/job-definition/actions/test.md#recursive),
follow the same rules: add a path for each submodule you want to keep. An
inline definition is only one file, so there is nothing to remove.

## Run

The dictionary list the actions that LAVA should execute on the DUT. The only
available key is `steps`.

`steps` is an array that will be transformed into a shell script that LAVA will
run on the DUT.

In this example, `run.steps` will be rendered into the following shell script:

```shell
--8<-- "tests/smoke.sh"
```

### LAVA test helpers

The LAVA Test Helpers are scripts maintained in the LAVA codebase, like
`lava-test-case`. These are designed to work using only the barest
minimum of operating system support, to make them portable to all deployments.
The helpers are mainly used to:

* embed information from LAVA into the test shell
* support communication with LAVA during test runs

The helpers communicate with LAVA by printing signals like
`<LAVA_SIGNAL_TESTCASE TEST_CASE_ID=pwd RESULT=pass>` on the serial console.
If the kernel also prints its messages on that console, a kernel message can
corrupt a signal and abort the job. Set
[`lava-signal: kmsg`](../../technical-references/job-definition/actions/test.md#lava-signal)
on the test definition in the job to send the signals through the kernel log
instead. See
[kernel messages corrupting LAVA signals](../advanced-tutorials/debugging-job.md#kernel-messages-corrupting-lava-signals).

#### lava-test-case

##### Result

Record a test result using the `--result` argument:

```shell
lava-test-case <test-case-id> --result <pass|fail|skip|unknown> [--measurement <val>] [--units <unit>] [--output <file>]
```

##### Shell

Record a test result using the `--shell` command exit code:

```shell
lava-test-case <test-case-id> --shell <command>
```

If `<command>` exits with 0, the result is `pass`. Otherwise, it is `fail`.

!!! warning
    When using `--shell`, multiple commands or combined on-liner command with pipes
    and redirects should be quoted so it is passed as a single argument and the final
    exit code is checked.
    ```yaml title="Correct"
    - lava-test-case check-os --shell "cat /etc/os-release | grep 'ID=debian'"
    ```
    If not quoted, only the exit code of the first command is checked and a
    `| grep <pattern>` check could potentially prevent the helper from sending
    the LAVA test result signal and lead to missing test result.
    ```yaml title="Incorrect"
    - lava-test-case check-os --shell cat /etc/os-release | grep "ID=debian"
    ```

##### Output

Attach output from a file to a test result using `--output`:

```shell
lava-test-case <test-case-id> --result <result> --output <file>
```

This streams the contents of `<file>` between start/end test case signals,
similar to how `--shell` captures command output. Useful when the test output
has already been saved to a file by a previous step.

#### lava-test-set

Group test cases into named sets. This allows test writers to subdivide
results within a single test definition using an arbitrary label:

```shell
lava-test-set start <name>
lava-test-set stop
```

```yaml
steps:
  - lava-test-set start network-tests
  - lava-test-case ping --shell ping -c4 localhost
  - lava-test-set stop
```

#### lava-test-reference

Some test cases may relate to specific bug reports or have specific URLs
associated with the result. This help can be used to associate a URL with a
test result:

```shell
lava-test-reference <test-case-id> --result <result> --reference <url>
```

!!! note
    The URL should be a simple file reference, complex query strings could
    fail to be parsed.

#### lava-kvm

Drive the device's keyboard, mouse and screen through the KVM it is connected
to. The dispatcher runs the worker's KVM client, koidaemon's `koictl` unless
the dispatcher configuration names another with `kvm_command`. The client
knows the device by its LAVA name, or by its
[`kvm_target`](../../technical-references/configuration/device-dictionary.md#kvm_target).
The dispatcher runs each request on the worker and `lava-kvm` exits with its
return code:

```shell
lava-kvm snapshot [LABEL]           # attach a picture of the screen to the job
lava-kvm type TEXT                  # type text, with a US keyboard layout
lava-kvm press KEY...               # e.g. f2, enter, ctrl+alt+delete
lava-kvm key-down KEY
lava-kvm key-up KEY
lava-kvm move X Y                   # screen pixels from the top-left corner
lava-kvm click [BUTTON] [X Y]       # left, right or middle
lava-kvm double-click [BUTTON] [X Y]
lava-kvm mouse-down [BUTTON]
lava-kvm mouse-up [BUTTON]
lava-kvm scroll NOTCHES             # positive scrolls up
lava-kvm storage-insert stick|cdrom IMAGE [writable]
lava-kvm storage-eject
```

Each snapshot is attached to the job as `kvm_snapshot-NNN-LABEL.png`, shown in
the job log where it was taken, with a result of that name in the test
definition's suite. `lava-kvm` needs `base64` on the device, and must run in
the foreground of the test shell.

`storage-insert` presents a disk image to the device as a USB stick or a CD
drive, if the device's KVM can emulate one, replacing whatever it presented
before. `storage-eject` disconnects it. `IMAGE` is the name of a file the job
has on the worker: one fetched by a `downloads` deploy, or one a docker test
shell wrote to `/lava-downloads` (the image can be named that way too, as
`/lava-downloads/disk.img`). The file is looked for in the test's namespace
first, then in any other namespace that has exactly one file of that name.
Only `stick` images can be `writable`.

```yaml
- deploy:
    to: downloads
    namespace: images
    images:
      installer:
        url: https://example.com/installer.iso
- test:
    namespace: board
    definitions:
    - from: inline
      name: installer
      path: inline/installer.yaml
      repository:
        metadata:
          format: Lava-Test Test Definition 1.0
          name: installer
        run:
          steps:
          - lava-kvm storage-insert cdrom installer.iso
```

A device that is already running sees a new image as new media in the same
drive. Whether that drive is a stick or a CD is fixed when the device finds
the KVM's USB device, normally at boot: to switch between the two, reboot
the device or have it look for USB devices again.

#### Attaching files

Files left in `$LAVA_OUTPUT_DIR` by a device command (a job `command` action,
or `lava-device-command` in a docker test) are attached to the job. They are
uploaded as they are made, shown in the job log, listed by the REST API at
`jobs/<id>/attachments/`, and each gets a test result. Images are shown in the
log; other files are linked. The server limits their size and number with
`ATTACHMENT_MAX_SIZE`, `ATTACHMENT_MAX_TOTAL_SIZE` and `ATTACHMENT_MAX_COUNT`.

#### lava-test-raise

Raise a `TestError` to abort the current test job immediately:

```shell
lava-test-raise <message>
```

This is useful when a setup step fails and running subsequent tests would be
pointless. The message is included in the error reported by LAVA.

#### lava-job-end

End the whole job now, with the given result:

```shell
lava-job-end complete|incomplete [reason]
```

The rest of the test and any later actions are skipped. The device is still
powered off and the job finishes as `Complete` or `Incomplete`. For
`incomplete`, the reason is the error message of the `lava/job` result, as for
`lava-test-raise`. A `lava/job-end` test case records the request.

This is for jobs that are done early, such as an interactive session that is
no longer needed, so they need not be canceled. It is refused in multinode
jobs.

#### lava-background-process-

Manage background processes during the test:

```yaml
steps:
  - lava-background-process-start MON --cmd "top -b"
  - ./run-my-tests.sh
  - lava-background-process-stop MON
```

### Device Information Helpers

Some elements of the static device configuration are exposed to the test shell,
where it is safe to do so and where the admin has explicitly configured the
information.

#### lava-target-ip

Prints the target's IP address if configured by the admin in device dictionary
using [device_ip](../../technical-references/configuration/device-dictionary.md#device_ip).
Devices with a fixed IPv4 address configured in the device dictionary will populate
this field. Test writers can use this in an Docker container to connect to the device:

```shell
ping -c4 $(lava-target-ip)
```

#### lava-target-mac

Prints the target's MAC address if configured by the admin in device dictionary
using [device_mac](../../technical-references/configuration/device-dictionary.md#device_mac).
This can be useful to look up the IP address of the device:

```shell
echo $(lava-target-mac)
```

#### lava-echo-ipv4

Prints the IPv4 address for a given network interface using `ifconfig` or `ip`:

```shell
lava-echo-ipv4 <interface>
```

#### lava-target-storage

Prints available storage devices if configured by the admin in device dictionary
using [storage_info](../../technical-references/configuration/device-dictionary.md#storage_info).

Without arguments, outputs one line per device with the name and value separated
by a tab:

```shell
$ lava-target-storage
UMS	/dev/disk/by-id/usb-Linux_UMS_disk_0_WaRP7-0xac2400d300000054-0:0
SATA	/dev/disk/by-id/ata-ST500DM002-1BD142_W3T79GCW
```

With a name filter, outputs only the matching device value:

```shell
$ lava-target-storage UMS
/dev/disk/by-id/usb-Linux_UMS_disk_0_WaRP7-0xac2400d300000054-0:0
```

If there is no matching name, exits non-zero and outputs nothing.

### Using custom scripts

When multiple steps are necessary to run a test and get usable output, write a
custom script to go alongside the YAML and execute it as a run step:

```yaml
run:
  steps:
    - ./my-script.sh arguments
```

You can choose whatever scripting language you prefer, as long as it is
available in the test image. The best practices are:

* Be verbose - Add progress messages, error handling, and debug output so
  that test logs are useful during triage. Control the total amount of output
  to keep logs readable.
* Watch out for `cd` - If you change directories inside a script, save the
original working directory first and return to it at the end.
* Wait for subprocesses - In Python, use `subprocess.check_call()` or
`subprocess.run()` instead of `subprocess.Popen()` when calling LAVA helpers.
`Popen` returns immediately, which can cause output to arrive after the test
definition finishes and lead to missing results.
* Make it portable - Scripts should check if the LAVA helper in `$PATH` to
determine whether they are running inside LAVA. When the helper is not available,
report results with `echo` or `print()` instead. This allows the same script to
run both inside and outside of LAVA, helping developers reproduce issues without
the full CI system.

    ```shell
    #!/bin/sh
    if command -v lava-test-case >/dev/null 2>&1; then
        lava-test-case my-test --result pass
    else
        echo "my-test: pass"
    fi
    ```

See also [test writing guidelines](https://github.com/Linaro/test-definitions/blob/master/docs/test-writing-guidelines.md#test-writing-guidelines), typically the **Running in
LAVA** section. For test definition examples that follow the best practices,
see [automated](https://github.com/Linaro/test-definitions/tree/master/automated).

## Install

Before running the run steps, LAVA can also `install` some Git repositories and
run arbitrary shell commands to prepare for the following test runs.

### git-repos

Specifies the Git repositories to be cloned into the test working directory.
The repositories are cloned on the LAVA worker and applied to the test image as
part of the LAVA overlay.

```yaml
install:
  git-repos:
    - url: https://gitlab.com/lava/lava.git
      branch: 2026.01
      destination: lava202601
```

### steps

Specifies arbitrary shell commands to run during the install phase. The install
steps are run directly on the DUT.

```yaml
install:
  git-repos:
    - url: https://example.com/repo.git
  steps:
    - cd repo
    - make install
```

## Expected

The `expected` dictionary allows users to define a list of expected test cases.
Test case present in the results but not in the expected list is forcibly reported
as `fail`. At the end of each test run, missing expected test cases from the test
results are reported as `fail` as well.

With the following test definition example, tc5 and tc6 will be reported as
`fail` because they are unexpected. Likewise, tc3 and tc4 will be reported as
`fail` because they are missing.

```yaml title="Test definition"
metadata:
  format: Lava-Test Test Definition 1.0
  name: expected-testdef-example
run:
  steps:
  - lava-test-case tc1 --result pass
  - lava-test-case tc2 --result fail
  - lava-test-case tc5 --result pass
  - lava-test-case tc6 --result fail
expected:
  - tc1
  - tc2
  - tc3
  - tc4
```

The list can be defined in either the test definition or the job definition. If
both are provided, the value in the job definition takes precedence.

!!!warning "Limitation"
    Expected test cases defined in test definition from `git` are checked and
    reported after test execution. If the test definition not get executed at
    all, they are not reported. The limitation exists because these test
    definitions and the expected test case lists defined inside may be
    unreachable or not deployed yet when job exists on error. If you need
    consistent and predictable job results for the test suites and cases, you
    should provide the expected test cases in the
    [job definition](../../technical-references/job-definition/actions/test.md#expected).

--8<-- "refs.txt"
