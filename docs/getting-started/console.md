---
title: The console
description: "What each page of rask's console shows and what you can do there, with a picture of each."
---

# The console

The console is the lakehouse's website. You sign in with your own account, and it shows what you may see and no more. An
action you may not take is grey and says why, or is not offered.

The pictures show a small made-up project; click one to see it in full size. `make docs-pictures` takes them from the console
in this repository, so run it after a change to a page shown here.

## Home

![Home: what needs attention, the tables that changed last, and your projects](../assets/console/home.webp)

**Needs attention** names what somebody should look at: a table whose maintenance is due or failed, something in the trash
that will soon be gone for good, an event the bus refused. The page also lists the tables that changed last, and your
projects.

From any page, ++ctrl+k++ finds a table by a part of its name. The bell lists what you changed in this browser tab, and
whether the catalog confirmed it.

## A project

![A project's overview: where its tables are, and what changed last](../assets/console/project.webp)

A project is a group of people and the storage they share. The menu on the left belongs to the open project, and the box
above it moves to another one. Somebody who was given one table in a project, and is no member of it, can open the project
too, and sees that table and the way to it.

| Page | What it is for |
| --- | --- |
| **Overview** | The project at a glance, and the labels it defines |
| **Warehouses** | The tables. A warehouse is one bucket, a namespace is a folder in it, and tables lie in namespaces |
| **Members** | Who belongs to the project, and who administers it |
| **Roles** | Groups of people and programs that get access together |
| **Access** | Who holds which right on the project |
| **Activity** | What was written and changed, and by whom |

## A table

![A table's overview beside the tree of warehouses](../assets/console/table.webp)

The tree beside the menu opens warehouses, namespaces and tables. A table's **Overview** shows its size and its last write,
and three things that say how to treat it:

- **Labels** are words the project defines, such as how sensitive a table is. They describe and forbid nothing.
- **The data contract** names the columns the table's owner promises to keep. The catalog refuses a write that breaks it
  ([more](../DATA-CONTRACT.md)).
- **A classified column** is marked in the list of columns. The catalog then hands out no key to the table's files, and its
  rows are read through the catalog alone.

**Settings** holds everything that changes the table: its columns and properties, adding, updating and deleting rows, its
indexes, how long old versions are kept, and renaming, protecting or dropping it.

### Preview

![A table's rows](../assets/console/preview.webp)

Reads rows of the table. Choose the version, the columns and how many rows. The choice stands in the page's address, so a
link shows a colleague the same rows, if they may read the table.

### Versions

![A table's versions, with one of them open](../assets/console/versions.webp)

Every write makes a version. The list says who made it, with which job and how many rows changed, and an open version says
which tables it was made from. Whoever may read the table sees these people's names, where the catalog knows them. You
can go back to an older version, give one a name (a tag), or start a branch, where writes leave the table itself alone.

### Lineage

![Which tables a table was made from, and by which jobs](../assets/console/lineage.webp)

Draws where the table came from and what was made from it. A box is a table, or a job that wrote a table from others. A
table's box opens its page, and the version on a line opens that commit. **2 steps** goes one table further back and
forward. The drawing holds what the jobs told the catalog, so
[a job names its run and the tables it reads](python.md#name-the-run-and-its-inputs). More in [Lineage](../LINEAGE.md).

### Access

![Who can do what with a table, and through what](../assets/console/access.webp)

One line for each person or program: what they can do with this table, and through what. A right can be given on the table
itself, or on the namespace, the warehouse or the project above it, and it holds for everything beneath. An open line draws
that path. **Give access** gives a right, and the same page takes it back.

A project, a warehouse and a namespace have the same page. Somebody who was given a table in one of them sees it too, but has no
line in its list. A warehouse and a namespace name those people under **Access to what is in it**.

### Connect

![The code that opens a table from Python](../assets/console/connect.webp)

The code that opens this table with the normal Lance libraries, and a button that copies your token. The token carries all
your rights until it expires, so treat it as a password. For a job, read [Use rask from Python](python.md).

## The workbench

![Rows, versions and lineage of one table side by side](../assets/console/workbench.webp)

Rows, versions and lineage of one table beside each other, and if you like the list of tables and the newest events too.
Drag a tab to move it, let one fill the page, or open it in a window of its own. **Views** keeps an arrangement you like.

## The whole lakehouse

![The governance events of the lakehouse](../assets/console/events.webp)

Whoever administers the whole lakehouse has the group **Estate** in the menu. **Users & roles** answers who can do what, and
why. **Events** lists each change to rights, projects, warehouses and tables, with who made it.
