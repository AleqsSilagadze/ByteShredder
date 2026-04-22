SecureWipe Pro

SecureWipe Pro არის ტერმინალზე დაფუძნებული ინსტრუმენტი, რომელიც თავისუფალ დისკის სივრცეს ავსებს შემთხვევითი ბაიტებით, რათა წაშლილი მონაცემების აღდგენა მნიშვნელოვნად გართულდეს.

SecureWipe Pro is a terminal-based tool that fills free disk space with random data, making recovery of previously deleted files significantly harder.

ძირითადი იდეა / Core idea

ფაილის წაშლა არ ნიშნავს მის სრულ გაქრობას — მონაცემები რჩება დისკზე, სანამ არ გადაიწერება. ეს ინსტრუმენტი სწორედ ამ თავისუფალ სივრცეს “აფუჭებს” შემთხვევითი მონაცემებით.

Deleting a file does not fully remove it — the data remains until overwritten. This tool overwrites free space to eliminate those remnants.

შესაძლებლობები / Features
თავისუფალი სივრცის overwrite შემთხვევითი ბაიტებით
რამდენიმე pass (1 / 3 / 7 ან custom)
რეალურ დროში პროგრესი და სიჩქარე
ETA გამოთვლა
multi-drive მხარდაჭერა (sequential ან parallel)
scan-only რეჟიმი (სიჩქარის ტესტი)
უსაფრთხო shutdown (Ctrl+C)
გამოყენება / Usage
python SecureWipe.py
python SecureWipe.py --drives C D
python SecureWipe.py --passes 3
python SecureWipe.py --scan-only
python SecureWipe.py --parallel
მნიშვნელოვანი შენიშვნა / Important note

ეს ინსტრუმენტი არ შლის არსებულ ფაილებს. ის მხოლოდ თავისუფალ სივრცეს ავსებს.

This tool does not delete existing files. It only overwrites free space.

გაფრთხილება / Warning

გამოიყენე მხოლოდ საკუთარ სისტემებზე. არასწორად გამოყენებამ შეიძლება გამოიწვიოს დისკის დროებითი გადატვირთვა ან performance-ის შემცირება.

Use only on systems you own. Improper use may temporarily affect disk performance.
