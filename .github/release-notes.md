Buddy is a free assistant that runs on your own Windows PC. This version fixes setup, so please use it instead of v0.1.1.

**If v0.1.1 did not work for you, this is why**
- Setup could fail with "untrusted mount point" and close without a message.
- Buddy closed itself when you clicked **Continue** in the welcome window.
- PCs with an NVIDIA graphics card were set up as if they had none.

**New**
- Buddy tests the models you have on real file tasks and can pick the best one for your PC.
- If the model engine fails or crawls because the graphics card is full, Buddy moves the model to the processor and tries again.
- New tools for adding to and copying files, and a guard against overwriting a file with much less text.
- Offline mode that you can check yourself.
- If setup fails, it says why, keeps a log and can be finished later. Your own Ollama settings are kept.

**Install:** download and run `BuddySetup.exe`. You need Windows 10 or 11, internet for setup and about 8 GB of memory. To update from v0.1.1, run it over the old version. Your chats and settings stay.

**Good to know**
- The installer is not signed yet, so Windows may warn about an unknown publisher.
- It was tested on one Windows 11 PC and on GitHub's clean Windows machine, not yet on a low-end PC.
- Small models make mistakes. Read each approval before you accept it.
- Replies use the Piper voice. The cloned voice is now an optional extra.
