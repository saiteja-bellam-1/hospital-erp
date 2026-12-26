import React from 'react';
import { ChevronDown } from 'lucide-react';
import { Button } from './ui/button';
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger,
} from './ui/dropdown-menu';

const CLASS_NAME = 'h-7 px-3 text-xs text-indigo-600 hover:text-indigo-800';

/** Prints a blank Rx; shows a menu when the hospital has more than one format. */
export default function BlankRxButton({ formats = [], onPrint }) {
  if (formats.length <= 1) {
    return (
      <Button size="sm" variant="ghost" className={CLASS_NAME} onClick={() => onPrint(formats[0]?.id)}>
        Blank Rx
      </Button>
    );
  }
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button size="sm" variant="ghost" className={CLASS_NAME}>
          Blank Rx <ChevronDown className="h-3 w-3 ml-1" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start">
        {formats.map((format) => (
          <DropdownMenuItem key={format.id} onSelect={() => onPrint(format.id)}>
            {format.name}
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
