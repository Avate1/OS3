# Optical Space Surveillance Station (OS3)

This is the first post-dissertation-submission version of the OS3 Raspberry Pi Control software. The software must run on a Raspberry Pi configured with all the appropriate python modules.

## Installation Instructions
### Python Modules
The software depends on a number of python modules and other software that must also be installed to the Raspberry Pi.
Most of the required modules are pre-installed with the Raspberry Pi OS. You must manually install the GPhoto2 python interface:
`python3 -m pip install gphoto2`

### Other Setup
#### GPhoto2
The GPhoto2 software is used to control the camera. The installation process is a bit convoluted, but [this guide](https://pimylifeup.com/raspberry-pi-dslr-camera-control/) provides step-by-step instructions to set it up and test it.

#### GPS Time
Configuring the Raspberry Pi to set the system clock using the GPS rather than the internet requires installing some new time management tools. The process used on the existing Raspberry Pi is given in [this guide](https://austinsnerdythings.com/2021/04/19/microsecond-accurate-ntp-with-a-raspberry-pi-and-pps-gps/).

#### Auto-Run
To make this much easier to use, the python files can be configured to auto-run when the Pi starts up.

##### Configure the Pi to run `boot.py` on startup to configure GPIO:
- Edit the rc.local file: `sudo nano /etc/rc.local`
- Add the following lines before the `exit 0` line:
    ```
    cd /
    python3 /home/pi/Documents/OS3_1.0/boot.py
    ```

##### Run the OS3 software at log in:
- Edit the .bashrc file: `sudo nano /home/pi/.bashrc`
- Add the following lines at the end of the file:
    ```
    cd /home/pi/Documents/OS3_1.0
    python3 OS3_1.0.py
    ```

##### Auto-Mount USB Drives
- Create the directory for the USB drive (already done on the Pi I used): `sudo mkdir /mnt/usb`
- Find the UUID of your USB drive: `sudo ls -l /dev/disk/by-uuid/`
    - on the line ending sda1, find the UUID in the format FFFF-FFFF and make a note of it
- Edit the fstab file: `sudo nano /etc/fstab`
- Add the following line to the end:
    ```
    UUID=FFFF-FFFF /mnt/usb vfat uid=pi,gid=pi 0 0
    ```
- Reboot the Pi

##### Enable Auto log-in
- Use the Raspi-config tool to enable auto log in by running `sudo raspi-config`
- Go to System > log in > console with auto login. _This might not be exactly how the menu is worded in the OS_

## Run Instructions
With auto-run enabled, the software should run automatically when the Raspberry Pi is turned on. It may take around 30-60 seconds to boot up and start running.

If you're regularly accessing the Pi with SSH, disable auto login. The software will then run as soon as you make the SSH connection.

The software can be stopped at any time by using `ctrl + c`. If the motor is moving, the movement will finish before the software exits.

For the software to run, there needs to be a schedule file in the appropriate directory. Currently the easiest way to get this file is to copy it from a USB drive. During initial development, I made a schedule generator for testing that created a schedule file with random positions scheduled for the next few minutes after the generator is run. I can make that available if needed.

## Future Changes
#### Software Additions
- Implement automatic calibration of the device using images of the stars
- Automatically get the latest schedule for the next observation windows. This could either be generated online, or generated elsewere and downloaded over the internet. If downloading from a web server, the Raspberry Pi should make the request with its GPS coordinate, so that the web server can provide a schedule for the device's location.
- Copy images from the camera to the Raspberry Pi's SD card as they are taken. They can then be uploaded to a cloud storage location
- Work out how to use an ethernet cable to SSH into the Raspberry Pi - would allow control of it without having to have both devices connected to the same network

#### Hardware Changes
These potential hardware changes would most likely require redesigning the PCB
- Change the connector for the motors to a system that would allow them to be connected and removed easily. Something [like this](https://uk.rs-online.com/web/p/pluggable-terminal-blocks/1896032?gb=s) with accompanying PCB mounted socket could be used - it's easy to put together but wires can stay in place when removed from the PCB.
- Major Addition: Add more power inputs:
    - A connector for a 12V battery - would be wise to add some input voltage protection to this
    - Change the current DC barrel jack to a standard size one so that an adapter isn't needed
    - Add an USB C input so that a portable power bank can be used. To get a high enough voltage and enough power, USB C with Power Delivery will be needed, which needs a power bank capable of this, and a power delivery management chip on the PCB to negotiate the higher power with the power source.


## Credits
**Authors:** Jake Heath, _University of Surrey_  
**Email:** jakeeh9@gmail.com

**Developed in collaboration with:** James Morbin, _University of Surrey_