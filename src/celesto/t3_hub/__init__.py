# Copyright 2026 Celesto AI
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""`celesto t3 hub`: one T3 Code address that gives every chat its own computer.

The hub runs an unmodified T3 Code server for sign-in, settings and projects,
and a proxy in front of it. The proxy starts a cloud computer for each chat,
sends that chat's traffic to the T3 Code server on it, and merges the chat lists.
"""
