# Copyright (c) 2023, Frappe and contributors
# For license information, please see license.txt
from __future__ import annotations

import json
import os
import re
import shutil
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

import frappe
import pygit2
import pymysql
from frappe.model.document import Document

from wiki.wiki.doctype.wiki_page.search import build_index_in_background, drop_index

if TYPE_CHECKING:
	from wiki.wiki.doctype.wiki_page.wiki_page import WikiPage

FILE_REGEX = re.compile(r"/files/([\w\-\/\.%]+)")


class WikiSpace(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from frappe.website.doctype.top_bar_item.top_bar_item import TopBarItem

		from wiki.wiki.doctype.wiki_group_item.wiki_group_item import WikiGroupItem

		app_switcher_logo: DF.AttachImage | None
		dark_mode_logo: DF.AttachImage | None
		favicon: DF.AttachImage | None
		git_branch: DF.Data | None
		git_password: DF.Password | None
		git_subfolder: DF.Data | None
		git_url: DF.Data | None
		git_username: DF.Data | None
		last_synced_git_commit: DF.Data | None
		light_mode_logo: DF.AttachImage | None
		navbar_items: DF.Table[TopBarItem]
		route: DF.Data
		space_name: DF.Data | None
		wiki_sidebars: DF.Table[WikiGroupItem]
	# end: auto-generated types

	def before_insert(self):
		# insert a new wiki page when sidebar is empty
		if not self.wiki_sidebars:
			wiki_page = frappe.get_doc(
				{
					"doctype": "Wiki Page",
					"title": "New Wiki Page",
					"route": f"{self.route}/new-wiki-page",
					"published": 1,
					"content": f"Welcome to Wiki Space {self.route}",
				}
			)
			wiki_page.insert()

			self.append(
				"wiki_sidebars",
				{
					"wiki_page": wiki_page.name,
					"parent_label": "New Group",
				},
			)

	def before_save(self):
		self.update_wiki_page_routes()

	def update_wiki_page_routes(self):
		# prepend space route to the route of wiki page
		old_route = frappe.db.get_value("Wiki Space", self.name, "route")
		if not old_route or self.route == old_route:
			return

		for i, wiki_sidebar in enumerate(self.wiki_sidebars):
			wiki_page = frappe.get_value("Wiki Page", wiki_sidebar.wiki_page, ["name", "route"], as_dict=1)
			wiki_page_route = wiki_page.route.replace(old_route, self.route, 1)

			frappe.publish_progress(
				percent=i * 100 / len(self.wiki_sidebars),
				title=f"Updating Wiki Page routes - <b>{self.route}</b>",
				description=f"{i}/{len(self.wiki_sidebars)}",
			)

			try:
				if wiki_page_route:
					frappe.db.set_value(
						"Wiki Page",
						wiki_sidebar.wiki_page,
						"route",
						wiki_page_route,
					)
			except Exception as e:
				if isinstance(e, pymysql.err.IntegrityError):
					frappe.throw(f"Wiki Page with route <b>{wiki_page.route}</b> already exists.")
				else:
					raise e

	def on_update(self):
		build_index_in_background()

		# clear sidebar cache
		frappe.cache().hdel("wiki_sidebar", self.name)

	def on_trash(self):
		drop_index()

		# clear sidebar cache
		frappe.cache().hdel("wiki_sidebar", self.name)
		build_index_in_background()

	@frappe.whitelist()
	def export_to_git(self):
		"""
		Export wiki pages and their linked files into a git-friendly folder structure.

		Structure:

		<git_sync_folder>/
			files/
			<Sidebar Label>/
				<Page Title>.MD

		MD Frontmatter:

		---
		route: create-site
		allow_guest: 1
		published: 1
		---
		"""

		base_folder = Path(self.git_sync_folder)

		# Reset export folder
		if base_folder.exists():
			shutil.rmtree(base_folder)
		base_folder.mkdir(parents=True, exist_ok=True)

		# Track file docs once (avoid duplicates)
		file_docs = set()

		# Pre-create a folder for each Sidebar Label
		for item in self.wiki_sidebars:
			(base_folder / item.parent_label).mkdir(parents=True, exist_ok=True)

		# Export each wiki page
		for item in self.wiki_sidebars:
			page: WikiPage = frappe.get_doc("Wiki Page", item.wiki_page)

			page_folder = base_folder / item.parent_label
			page_path = page_folder / f"{page.title}.MD"

			relative_route = page.route.lstrip(f"{self.route}/")

			frontmatter = (
				f"---\n"
				f"route: {relative_route}\n"
				f"allow_guest: {1 if page.allow_guest else 0}\n"
				f"published: {1 if page.published else 0}\n"
				f"---\n\n"
			)

			body = page.content or ""

			# Extract and rewrite file URLs
			file_names = FILE_REGEX.findall(body)
			if file_names:
				file_urls = [f"/files/{file_name}" for file_name in set(file_names)]
				temp_file_doc_infos = frappe.get_all(
					"File",
					filters={"file_url": ("in", file_urls), "is_folder": 0},
					fields=["name", "file_name", "file_url"],
				)

				for file_info in temp_file_doc_infos:
					body = body.replace(file_info.file_url, f"../files/{file_info.file_name}")
					file_docs.add(file_info.name)

			page_path.write_text(frontmatter + body, encoding="utf-8")

		# Dump linked files
		files_folder = base_folder / "files"
		files_folder.mkdir(parents=True, exist_ok=True)

		bench_sites = Path(frappe.utils.get_bench_path()) / "sites"

		for doc_name in file_docs:
			doc = frappe.get_doc("File", doc_name)
			source_path = bench_sites / doc.get_full_path()
			destination_path = files_folder / doc.file_name

			if source_path.exists():
				shutil.copy2(source_path, destination_path)

		self.push_to_git()

	@frappe.whitelist()
	def sync_from_folder(self):
		remote = self.git_repo.remotes["origin"]
		remote.fetch(
			callbacks=pygit2.RemoteCallbacks(
				credentials=pygit2.credentials.UserPass(self.git_username, self.get_password("git_password"))
			)
		)

		branch = self.git_repo.head.shorthand
		remote_ref = f"refs/remotes/origin/{branch}"
		remote_commit = self.git_repo.lookup_reference(remote_ref).target

		merge_info, _ = self.git_repo.merge_analysis(remote_commit)

		if merge_info & pygit2.GIT_MERGE_ANALYSIS_UP_TO_DATE:
			print("Up to date.")

		# Below code putting stuffs in staging
		# if merge_info & pygit2.GIT_MERGE_ANALYSIS_FASTFORWARD:
		# 	# move HEAD first then checkout
		# 	self.git_repo.head.set_target(remote_commit)
		# 	self.git_repo.checkout_head()  # <-- replaces checkout_tree()
		# 	print("Fast-forwarded.")

		# Find the files changed since last sync
		last_commit = self.last_synced_git_commit
		commits = []
		for commit in self.git_repo.walk(self.git_repo.head.target, pygit2.GIT_SORT_TIME):
			commits.append(commit)
			if str(commit.id) == last_commit:
				break
		commits.reverse()
		changed_files = set()
		for commit in commits:
			if not commit.parents:
				continue
			diff = self.git_repo.diff(commit.parents[0], commit)
			for delta in diff.deltas:
				changed_files.add(delta.new_file.path)

		# Filter out only the docs folder
		if self.git_subfolder:
			for file in list(changed_files):
				if not file.startswith(self.git_subfolder + "/"):
					changed_files.remove(file)
				else:
					changed_files.remove(file)
					changed_files.add(file[len(self.git_subfolder) + 1 :])

		frappe.msgprint(f"Found {len(changed_files)} changed files in git repository.")
		print(f"Changed files: {changed_files}")

		# Upload the files first
		file_folder = self.git_sync_folder + "/files"
		asset_file_map = {}

		for file_path in changed_files:
			if file_path.startswith("files/"):
				name = file_path[len("files/") :]
				source_path = os.path.join(file_folder, name)

				# Upload file
				file_doc = frappe.get_doc(
					{
						"doctype": "File",
						"file_name": name,
						"is_private": 0,
						"content": Path(source_path).read_bytes(),
						"folder": "Home/Attachments",
					}
				)

				file_doc.insert()
				asset_file_map[name] = file_doc

		frappe.msgprint(str(asset_file_map))
		changed_docs: dict[str, dict] = {}  # topic -> [list of files]

		# Scan through existing docs and add the docs which are changed
		for directory in os.listdir(self.git_sync_folder):
			if directory == "files":
				continue
			topic_folder = os.path.join(self.git_sync_folder, directory)
			if not os.path.isdir(topic_folder):
				continue
			for file_name in os.listdir(topic_folder):
				source_path = os.path.join(topic_folder, file_name)
				if not os.path.isfile(source_path):
					continue

				content = Path(source_path).read_text(encoding="utf-8")
				wiki_page: WikiPage | None = None
				wiki_metadata: dict = {}
				parsed_content = ""
				for f in asset_file_map:
					if f"/files/{f}" in content:
						wiki_metadata, parsed_content = self.parse_metadata_from_markdown(content)
						wiki_page = self.get_wiki_page(wiki_metadata.get("route", ""))
						break

				if wiki_page:
					for f in asset_file_map:
						content = parsed_content.replace(f"/files/{f}", asset_file_map[f].file_url)
					wiki_page.content = content
					wiki_page.save()

		# for file_path in changed_files:
		# 	if file_path.startswith("files/"):
		# 		continue
		# 	splitted = file_path.split("/")
		# 	if len(splitted) < 2:
		# 		continue
		# 	topic = splitted[0]
		# 	doc_title = splitted[1].rsplit(".", 1)[0]

		# 	changed_docs.setdefault(topic, []).append(doc_title)

		# frappe.msgprint(str(changed_docs))

		# if os.path.exists(file_folder):
		# 	for file_name in os.listdir(file_folder):
		# 		source_path = os.path.join(file_folder, file_name)
		# 		if os.path.isfile(source_path):
		# 			file_doc = frappe.get_doc(
		# 				{
		# 					"doctype": "File",
		# 					"file_name": file_name,
		# 					"is_private": 0,
		# 				}
		# 			)
		# 			file_map.append((file_name, file_doc.file_url))

	@frappe.whitelist()
	def push_to_git(self):
		if not self.git_repo:
			frappe.throw("Git repository not found.")

		# If there is no uncommitted changes or staged changes, return
		if not self.git_repo.status():
			frappe.msgprint("No changes to push to Git repository.")
			return

		# Git add
		index = self.git_repo.index
		index.add_all()
		index.write()

		# Git commit with message - "Wiki Space Update"
		author = pygit2.Signature("Tanmoy", "tanmoy@frappe.io")
		committer = author
		message = "chore: Wiki Space Update"
		tree = index.write_tree()
		if self.git_repo.head_is_unborn:
			self.git_repo.create_commit(
				"HEAD",
				author,
				committer,
				message,
				tree,
				[],
			)
		else:
			parent = self.git_repo.head.target
			self.git_repo.create_commit(
				"HEAD",
				author,
				committer,
				message,
				tree,
				[parent],
			)

		# Git pull to avoid conflicts
		remote = self.git_repo.remotes["origin"]
		remote.fetch()

		# Git push, user and password based authentication
		credentials = pygit2.credentials.UserPass(
			self.git_username,
			self.get_password("git_password"),
		)
		remote.push(
			["refs/heads/" + self.git_branch],
			callbacks=pygit2.RemoteCallbacks(credentials=credentials),
		)

		frappe.msgprint("Pushed to Git repository successfully.")

		self.last_synced_git_commit = str(self.git_repo.head.target)
		self.save()

	@property
	def git_repo(self) -> pygit2.Repository:
		return pygit2.Repository(self.git_repo_path)

	def get_wiki_page(self, route: str) -> WikiPage | None:
		if route.startswith("/"):
			route = route[1:]
		if name := frappe.db.exists("Wiki Page", {"route": f"{self.route}/{route}"}):
			return frappe.get_doc("Wiki Page", name)
		return None

	def parse_metadata_from_markdown(self, content: str) -> tuple[dict, str]:
		metadata = {}
		if content.startswith("---"):
			end_index = content.find("\n---", 3)
			if end_index != -1:
				frontmatter = content[3:end_index].strip()
				lines = frontmatter.split("\n")
				for line in lines:
					if ":" in line:
						key, value = line.split(":", 1)
						metadata[key.strip()] = value.strip()

		# Get the real content
		content_start = content.find("\n---", 3)
		if content_start != -1:
			content = content[content_start + 4 :].lstrip()
		return metadata, content

	@cached_property
	def git_sync_folder(self):
		path = self.git_repo_path
		if self.git_subfolder:
			path = os.path.join(path, self.git_subfolder)

		return path

	@cached_property
	def git_repo_path(self):
		path = frappe.get_site_path("private", "files", "git_sync", self.name)
		if path.startswith("./"):
			path = path[2:]

		return os.path.join(frappe.utils.get_bench_path(), "sites", path)

	@frappe.whitelist()
	def clone_wiki_space_in_background(self, new_space_route):
		frappe.enqueue(
			clone_wiki_space,
			name=self.name,
			route=self.route,
			new_space_route=new_space_route,
			queue="long",
		)


def clone_wiki_space(name, route, new_space_route):
	if frappe.db.exists("Wiki Space", new_space_route):
		frappe.throw(f"Wiki Space <b>{new_space_route}</b> already exists.")

	items = frappe.get_all(
		"Wiki Group Item",
		filters={"parent": name},
		fields=["wiki_page", "parent_label"],
		order_by="idx asc",
	)

	cloned_wiki_space = frappe.new_doc("Wiki Space")
	cloned_wiki_space.route = new_space_route

	for idx, item in enumerate(items, 1):
		frappe.publish_progress(
			idx * 100 / len(items),
			title=f"Cloning into new Wiki Space <b>{new_space_route}</b>",
			description=f"{idx}/{len(items)}",
		)
		cloned_doc = frappe.get_doc("Wiki Page", item.wiki_page).clone(route, new_space_route)
		cloned_wiki_space.append(
			"wiki_sidebars",
			{
				"wiki_page": cloned_doc.name,
				"parent_label": item.parent_label,
			},
		)

	cloned_wiki_space.insert()

	return cloned_wiki_space


@frappe.whitelist()
def update_sidebar(sidebar_items):
	sidebars = json.loads(sidebar_items)

	sidebar_items = sidebars.items()
	if sidebar_items:
		idx = 0
		for sidebar, items in sidebar_items:
			for item in items:
				idx += 1
				frappe.db.set_value(
					"Wiki Group Item", {"wiki_page": str(item["name"])}, {"parent_label": sidebar, "idx": idx}
				)

	for key in frappe.cache().hgetall("wiki_sidebar").keys():
		frappe.cache().hdel("wiki_sidebar", key)
